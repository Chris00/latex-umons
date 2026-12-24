#!/usr/bin/env python3
# -*- coding: utf-8 -*-
from typing import NamedTuple, List
import math, string
import csv, re
import subprocess, os, tempfile
import smtplib
from email.message import EmailMessage
from email.headerregistry import Address
import mimetypes # Guess MIME type based on file name extension
from optparse import OptionParser
from configparser import ConfigParser, ExtendedInterpolation
from multiprocessing import Pool

class Error(Exception):
    pass

class PDF(NamedTuple):
    filename: str
    stride: int

def pdftk_handle(i):
    # Assume i ≥ 0
    if i < 26:
        return(string.ascii_uppercase[i])
    else:
        l = []
        while i >= 26:
            l.append(string.ascii_uppercase[i % 26])
            i = i // 26
        l.append(string.ascii_uppercase[i])
        return("".join(l))

def pdf_slice(index: int, pdfs: List[PDF], outfile: str):
    """Create the file `outfile` containing the slice in PDFs
       corresponding to `index` (0 = first)."""
    cmd = ["pdftk"]
    h = 0
    for pdf in pdfs:
        cmd.append("{}={}".format(pdftk_handle(h), pdf.filename))
        h += 1
    cmd.append("cat")
    h = 0
    for pdf in pdfs:
        ofs = index * pdf.stride # 0 index based (but pages start at 1)
        cmd.append("{}{}-{}".format(pdftk_handle(h), ofs+1, ofs + pdf.stride))
        h += 1
    cmd.extend(["output", outfile])
    ret = subprocess.run(cmd)
    return(ret.returncode)

stride_re = re.compile("([0-9]+)page")

def pdf_create_from_args(args):
    """Create the list of PDFs filenames from `args`.
The names can embed the stride of the file."""
    pdfs = []
    for f in args:
        stride = 2
        m = stride_re.search(f)
        if m is not None:
            stride = int(m.group(1))
        pdfs.append(PDF(f, stride))
    return(pdfs)


class Student(NamedTuple):
    name: str
    email: str
    index: int  # index among the student WITH a exam copy in the CSV file.
                # It is supposed to be present in each of the PDFs
    marks: dict # name ↦ mark/20 or text.  Must be nonempty

    def email_address(self):
        (user, domain) = self.email.split("@")
        return Address(self.name, user, domain)

    def pdf_name(self, pdf_dir):
        return(os.path.join(pdf_dir, self.name + ".pdf"))

    def marks_str(self):
        l = []
        for test, m in self.marks.items():
            try:
                float(m) # Check if 'm' is a float
                l.append("* {}: {}/20".format(test, m))
            except ValueError:
                l.append("* {}: {}".format(test, m))
        return("\n".join(l))

def students_from_csv(csv_file):
    students = []
    index = 0
    with open(csv_file, newline="") as csvhandle:
        csvreader = csv.DictReader(csvhandle, skipinitialspace=True)
        for row in csvreader:
            prenom = row.pop("Prénom", row.pop("Prenom", ""))
            nom = row.pop("Nom", "")
            name = " ".join([nom, prenom])
            email = row.pop("email", row.pop("Email", None))
            matricule = row.pop("matricule", row.pop("Matricule", None))
            if (email is None or email == ""):
                if (matricule is not None and matricule != ""):
                    email = matricule + "@umons.ac.be"
                else:
                    email = None
            # All remaining columns are treated as "marks" if not
            # empty.  Marks are treated as strings.
            marks = {k: v for k, v in row.items()
                     if v is not None and v != ""}
            if marks:
                students.append(Student(name, email, index, marks))
                index += 1
    return(students)


### Sending emails

def global_conf_file():
    try:
        conf = os.environ["XDG_CONFIG_HOME"]
        return os.path.join(conf, "TeX/tests.ini")
    except KeyError:
        return os.path.expanduser("~/.config/TeX/tests.ini")

class Email:
    prof_name: str = None
    prof_email: str = None
    smtp_login: str = None
    smtp_server: str = None
    smtp_port: int = 587
    smtp_password: str = None
    subject: str = None
    message: str = None

    def __init__(self, conffile1):
        """Locate the config file and parse it.  The global config of
           the “tests” project is also checked as the info will likely
           be the same."""
        self.conf = ConfigParser(interpolation=ExtendedInterpolation())
        exists_ini = False
        global_conf = global_conf_file()
        if os.path.isfile(global_conf):
            self.merge(global_conf)
            exists_ini = True
        conffile0 = "tests.ini"
        if os.path.isfile(conffile0):
            self.merge(conffile0)
            exists_ini = True
        if os.path.isfile(conffile1):
            self.merge(conffile1)
            exists_ini = True
        if not exists_ini:
            raise Error("Aucun fichier de configuration"
                        " ({}, {}) trouvé.".format(conffile0, conffile1))
        # Check that all fields are known
        msg = "Créez un fichier {} ou {} avec ".format(conffile0, conffile1)
        msg = msg + "le champ \"{}\" dans la section [Prof]."
        if self.prof_name is None:
            raise Error(msg.format("name"))
        if self.prof_email is None:
            raise Error(msg.format("email"))
        if self.smtp_login is None:
            raise Error(msg.format("login"))
        if self.smtp_server is None:
            raise Error(msg.format("smtp"))
        if self.smtp_password is None:
            raise Error(msg.format("password"))
        msg = "Créez un fichier " + conffile1 + " avec le champ \"{}\" \
dans la section [Course]."
        if self.subject is None:
            raise Error(msg.format("subject"))
        if self.message is None:
            raise Error(msg.format("message"))


    def merge(self, conf_file):
        self.conf.read(conf_file)
        if "Prof" in self.conf:
            prof = self.conf["Prof"]
            self.prof_name = prof.get("name", self.prof_name)
            self.prof_email = prof.get("email", self.prof_email)
            self.smtp_login = prof.get("login", self.smtp_login)
            self.smtp_server = prof.get("smtp", self.smtp_server)
            self.smtp_port = prof.getint("port", self.smtp_port)
            self.smtp_password = prof.get("password", self.smtp_password)
        if "Course" in self.conf:
            course = self.conf["Course"]
            self.subject = course.get("subject", self.subject)
            self.message = course.get("message", self.message)

    def send1(self, conn, s: Student, pdf_file):
        """Send the message to the student `s` attaching `pdf_file`.
           The `conn` is passed so several messages can be send using
           the same connection."""
        msg = EmailMessage()
        msg["Subject"] = self.subject
        (prof_user, prof_domain) = self.prof_email.split("@")
        msg["From"] = Address(self.prof_name, prof_user, prof_domain)
        msg["To"] = s.email_address()
        # msg["Return-Receipt-To"] = self.prof_email
        # msg["Disposition-Notification-To"] = self.prof_email
        msg.set_content(self.message.format(marks=s.marks_str(),
                                            student=s.name,
                                            prof=self.prof_name))
        # We may just want to send the marks (or a message).
        if pdf_file is not None and pdf_file != "":
            ctype, encoding = mimetypes.guess_type(pdf_file)
            if ctype is None or encoding is not None:
                ctype = 'application/octet-stream'
            maintype, subtype = ctype.split('/', 1)
            with open(pdf_file, "rb") as fp:
                msg.add_attachment(fp.read(),
                                   maintype = maintype,
                                   subtype = subtype,
                                   filename = os.path.basename(pdf_file))
        conn.sendmail(self.prof_email, [s.email], msg.as_string())

    def connect(self):
        if self.smtp_port == 465:
            server = smtplib.SMTP_SSL(self.smtp_server)
            server.ehlo()
        else:
            server = smtplib.SMTP(self.smtp_server, self.smtp_port)
            server.ehlo()
            try:
                server.starttls()
            except smtplib.SMTPNotSupportedError:
                print("Ⓘ STARTTLS extension not supported by server.")
        server.login(self.smtp_login, self.smtp_password)
        return(server)

def main(csv_file, pdf_names, options):
    students = students_from_csv(csv_file)
    if len(students) == 0:
        print("Aucun étudiant avec une note.")
        exit(1)
    pdfs = pdf_create_from_args(pdf_names)
    pdf_dir = os.path.splitext(os.path.basename(csv_file))[0] + ".d"
    try:
        os.makedirs(pdf_dir)
    except FileExistsError:
        pass

    if options.send:
        if pdfs:
            print("Envoie sa copie à", flush=True)
        else:
            print("Envoie le message à", flush=True)
        email = Email(os.path.splitext(csv_file)[0] + ".ini")
        conn = email.connect()
        try:
            for st in students:
                if st.email is None:
                    print("-", st.name, ": PAS D'EMAIL.", "←" + "—"*20)
                else:
                    print("-", st.email_address(), flush=True)
                    if pdfs:
                        pdf_file = st.pdf_name(pdf_dir)
                        if not(os.path.isfile(pdf_file)):
                            pdf_slice(st.index, pdfs, pdf_file)
                        email.send1(conn, st, pdf_file)
                    else:
                        email.send1(conn, st, None)
        finally:
            conn.quit()
    else:
        if pdfs:
            print(f"Extrait (dans {pdf_dir}) les copies de")
            def make_pdf(st):
                print("-", st.index, st.name.ljust(30), st.marks, flush=True)
                pdf_slice(st.index, pdfs, st.pdf_name(pdf_dir))
            for st in students:
                make_pdf(st)
            # with Pool(processes=12) as p:
            #     p.map(make_pdf, students)
        else:
            print("Aucun fichier PDF, pas de copies à extraire.")


if __name__ == '__main__':
    ### Parse command line arguments
    usage = "usage: %prog [options] students.csv Q1.pdf ... QN.pdf"
    description="""\
Extrait et envoie les copies aux étudiants à partir de fichiers
reprenant les feuilles d'une question pour tous les étudiants.  Les
noms des PDFs peuvent inclure, par exemple, « 4pages » pour dire que
la question est sur 4 pages (pour chaque étudiant).  Par défaut, les
questions sont sur 2 pages (1 feuille recto-verso).  Si aucun fichier PDF
n'est mentionné, --send envoie uniquement le message (utile pour communiquer
des points)."""
    parser = OptionParser(usage=usage, description=description)
    parser.add_option("-s", "--send", default=False,
                      action="store_true", dest="send",
                      help="Email the PDF files to the students")

    (options, args) = parser.parse_args()

    if len(args) < 1:
        print("Au moins un fichier CSV est requis (see --help)")
        exit(1)

    try:
        csv_file = args[0]
        main(csv_file, args[1:], options)
    except Error as msg:
        print("⚠ Error:", msg)
