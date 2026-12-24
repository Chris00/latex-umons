#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "numpy",
#     "opencv-python-headless",
#     "pillow",
#     "pymupdf",
#     "scipy",
#     "sentencepiece",
#     "torch",
#     "transformers<5",
# ]
#
# # On Linux, the default version of torch comes with several GB of
# # libraries for NVIDIA cards.
# [[tool.uv.index]]
# name = "pytorch-cpu"
# url = "https://download.pytorch.org/whl/cpu"
# explicit = true
#
# [tool.uv.sources]
# torch = { index = "pytorch-cpu", marker = "sys_platform == 'linux'" }
# ///
"""Identify the students from the names handwritten on scanned exam copies.

    identify.py match students.csv Q1.pdf Q2_4pages.pdf ...
    identify.py review students.csv
    identify.py store

"match" compares the "Nom" and "Prénom" fields of each copy to all the names
of the class list and writes the most likely students to "identified.csv".
"review" then opens a page in your browser to check these results.  The
handwriting of the copies you confirm is kept in a store, common to all the
exams, whatever the directory they are in: the next time, the copies are also
compared to what the same students wrote before.  "store" tells what this
store contains and deletes old entries.

The class list is a CSV file with the columns Nom, Prénom (or Prenom) and,
optionally, matricule.  As for mathelem.py, a copy has 2 pages, unless the
name of the PDF says otherwise (e.g. "4pages"), and the names are on the odd
pages of each copy.

Everything is done on this computer.  The store holds personal data: it is
only readable by you, and must stay out of any repository.

Requirements: uv (https://docs.astral.sh/uv/), which installs what this
script needs the first time you run it.  Then download the recognition model
(more than 2 GB), also only once: identify.py download
"""

# pyright: reportUnusedCallResult=false
import argparse
import base64
import csv
import datetime
import hashlib
import html
import math
import os
import re
import secrets
import sqlite3
import sys
import unicodedata
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import NamedTuple

import cv2
import numpy as np
import pymupdf

import handwriting
from idbox import name_crops

MODEL = "microsoft/trocr-%s-handwritten"

# The scores are natural logarithms of probabilities.
SURE_LEAD = 10.0    # lead over the 2nd student for a copy not to be doubtful
WIDTH_RATIO = 5.2   # width / height of the images with a margin
MAX_DROP = 20.0     # do not assign a student that much worse than the best


# ---------------------------------------------------------------------------
# Students

class Student(NamedTuple):
    nom: str
    prenom: str
    matricule: str

    def __str__(self):
        name = f"{self.nom} {self.prenom}"
        return f"{name} ({self.matricule})" if self.matricule else name


def plain(s: str):
    """Without accents."""
    return "".join(c for c in unicodedata.normalize("NFD", s)
                   if not unicodedata.combining(c))


def name_key(nom: str, prenom: str):
    """Identifies a name whatever its case, accents, spaces and hyphens."""
    return "|".join(re.sub(r"[\W_]+", "", plain(s)).lower()
                    for s in (nom, prenom))


def read_students(path):
    with open(path, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f, skipinitialspace=True))
    students = []
    for row in rows:
        row = {(k or "").strip().lower(): (v or "").strip()
               for k, v in row.items() if not isinstance(v, list)}
        nom = row.get("nom", "")
        prenom = row.get("prénom", row.get("prenom", ""))
        if nom or prenom:
            students.append(Student(nom, prenom, row.get("matricule", "")))
    students = list(dict.fromkeys(students))
    if not students:
        sys.exit(f"No student found in {path} (columns Nom and Prénom)")
    return students


# ---------------------------------------------------------------------------
# Copies

class Copy(NamedTuple):
    file: str
    number: int             # from 1
    pages: tuple[int, int]  # first and last pages, from 1


def list_copies(pdf, pages_per_copy=None):
    """The copies of a PDF file."""
    n = pages_per_copy
    if n is None:
        m = re.search("([0-9]+)page", Path(pdf).name)
        n = int(m.group(1)) if m else 2
    with pymupdf.open(pdf) as doc:
        total = len(doc)
    if n < 1 or total % n != 0:
        sys.exit(f"{pdf}: {total} pages is not a multiple of {n} pages per "
                 + "copy (see --pages)")
    return [Copy(str(pdf), i + 1, (i * n + 1, (i + 1) * n))
            for i in range(total // n)]


def copy_crops(copy: Copy):
    """The list of the images of Nom and Prénom on the pages of the copy."""
    first, last = copy.pages
    with pymupdf.open(copy.file) as doc:
        crops = [name_crops(doc[p - 1]) for p in range(first, last + 1, 2)]
    return [c for c in crops
            if c is not None and any(img is not None for img in c)]


def to_png(img):
    _, png = cv2.imencode(".png", cv2.cvtColor(img, cv2.COLOR_RGB2BGR))
    return png.tobytes()


def from_png(png):
    img = cv2.imdecode(np.frombuffer(png, np.uint8), cv2.IMREAD_COLOR)
    return cv2.cvtColor(img, cv2.COLOR_BGR2RGB)


# ---------------------------------------------------------------------------
# Store of the handwriting of the students, common to all the exams

def default_store():
    data = os.environ.get("XDG_DATA_HOME") or "~/.local/share"
    return Path(data).expanduser() / "umons-tests" / "handwriting.db"


class Store:
    """What the students wrote on the copies confirmed by the user."""

    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.close(os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600))
        self.path.chmod(0o600)
        self.db = sqlite3.connect(self.path, timeout=30)
        self.db.execute("PRAGMA secure_delete = ON")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS crops (
              id INTEGER PRIMARY KEY,
              hash TEXT UNIQUE NOT NULL,     -- of the image
              name TEXT NOT NULL,            -- see name_key
              matricule TEXT NOT NULL,       -- "" if unknown
              field INTEGER NOT NULL,        -- 0: Nom, 1: Prénom
              png BLOB NOT NULL,
              date TEXT NOT NULL);""")

    def add(self, student: Student, crops):
        """Keep the crops, a list of (Nom, Prénom).  If one is already there
        under another name, it is a correction."""
        today = datetime.date.today().isoformat()
        with self.db:
            for pair in crops:
                for field, img in enumerate(pair):
                    if img is None:
                        continue
                    digest = hashlib.sha256(
                        repr((field, img.shape)).encode() + img.tobytes())
                    self.db.execute(
                        "INSERT INTO crops (hash, name, matricule, field, png,"
                        " date) VALUES (?, ?, ?, ?, ?, ?)"
                        " ON CONFLICT (hash) DO UPDATE SET"
                        " name = excluded.name,"
                        " matricule = excluded.matricule",
                        (digest.hexdigest(),
                         name_key(student.nom, student.prenom),
                         student.matricule, field, to_png(img), today))

    def crops_of(self, students):
        """For each student, the list of (id, field) of the crops known to
        be theirs.  The matricule prevails.  Without it, the name is only
        used if it designates a single person."""
        rows = self.db.execute(
            "SELECT id, name, matricule, field FROM crops").fetchall()
        in_store = {}       # name -> matricules
        for _, name, matricule, _ in rows:
            in_store.setdefault(name, set()).add(matricule)
        in_list = {}        # name -> number of students
        for s in students:
            key = name_key(s.nom, s.prenom)
            in_list[key] = in_list.get(key, 0) + 1
        found = []
        for s in students:
            key = name_key(s.nom, s.prenom)
            unique = (in_list[key] == 1
                      and len(in_store.get(key, set()) - {""}) <= 1)
            found.append([
                (i, field) for i, name, matricule, field in rows
                if (matricule == s.matricule if matricule and s.matricule
                    else name == key and unique)])
        return found

    def image(self, crop):
        return from_png(self.db.execute(
            "SELECT png FROM crops WHERE id = ?", (crop,)).fetchone()[0])

    def summary(self):
        return self.db.execute(
            "SELECT count(*), count(DISTINCT name || '/' || matricule),"
            " min(date), max(date) FROM crops").fetchone()

    def forget_before(self, date):
        with self.db:
            n = self.db.execute("DELETE FROM crops WHERE date < ?",
                                (date,)).rowcount
        self.db.execute("VACUUM")
        return n


# ---------------------------------------------------------------------------
# Reading

class TrOCR:
    """Gives the probability that an image reads as a given name.  This is
    much more reliable than reading the image, then looking for the name."""

    def __init__(self, size="large"):
        os.environ.setdefault("HF_HUB_OFFLINE", "1")    # nothing is sent
        try:
            import torch
            from transformers import (TrOCRProcessor,
                                      VisionEncoderDecoderModel, logging)
        except ImportError as e:
            sys.exit(f"{e}: run this script with uv (see identify.py --help)")
        self.torch = torch
        logging.set_verbosity_error()   # some weights are missing: not used
        try:
            self.proc = TrOCRProcessor.from_pretrained(MODEL % size,
                                                       use_fast=False)
            self.model = VisionEncoderDecoderModel.from_pretrained(
                MODEL % size).eval()
        except OSError:
            sys.exit("Model not found; to get it: "
                     + f"identify.py download --model {size}")
        # Recent processors are twice as fast with half the precision.
        if getattr(torch.cpu, "_is_avx512_bf16_supported", lambda: False)():
            self.model = self.model.to(torch.bfloat16)
        self.tok = self.proc.tokenizer
        self.start = next(i for i in (
            self.model.generation_config.decoder_start_token_id,
            self.model.config.decoder.decoder_start_token_id,
            self.tok.eos_token_id) if i is not None)

    @staticmethod
    def variants(name):
        """The ways of writing a name: letter case, with accents or not."""
        return sorted({case(s) for case in (str.title, str.upper)
                       for s in (name, plain(name))})

    def score(self, img, names):
        """The array of log P(name | img).  TrOCR distorts the images into
        squares: to depend less on their width, take the mean of the scores
        of the image and of the image with a white margin on its right."""
        h, w = img.shape[:2]
        score = self._score(img, names)
        margin = round(WIDTH_RATIO * h) - w
        if margin > 0:
            img = cv2.copyMakeBorder(img, 0, 0, 0, margin,
                                     cv2.BORDER_CONSTANT, value=(255,) * 3)
            score = (score + self._score(img, names)) / 2
        return score

    def _score(self, img, names):
        unique = sorted(set(names))
        owner, seqs = [], []
        for i, name in enumerate(unique):
            for v in self.variants(name):
                owner.append(i)
                seqs.append(self.tok(v, add_special_tokens=False).input_ids
                            + [self.tok.eos_token_id])
        with self.torch.inference_mode():
            pixels = self.proc(images=img, return_tensors="pt").pixel_values
            pixels = pixels.to(self.model.dtype)
            states = self.model.encoder(pixels).last_hidden_state
            logp = self._log_probabilities(states, seqs)
        best = np.full(len(unique), -np.inf)
        np.maximum.at(best, owner, logp)
        index = {name: i for i, name in enumerate(unique)}
        return best[[index[name] for name in names]]

    def _log_probabilities(self, states, seqs):
        """The logarithms of the probabilities of sequences of tokens given
        the output of the encoder.

        This is what the decoder of transformers computes, but on the tree
        of the prefixes of all the sequences: each prefix is only processed
        once, and so is the output of the encoder (it is not duplicated for
        each sequence).  This is what makes a long list of names tractable.
        """
        torch = self.torch
        attention = torch.nn.functional.scaled_dot_product_attention
        decoder = self.model.decoder.model.decoder

        def heads(x, att):      # (..., time, dim) -> (..., heads, time, dim')
            return x.view(*x.shape[:-1], att.num_heads,
                          att.head_dim).transpose(-3, -2)

        cross = [(heads(at.k_proj(states), at), heads(at.v_proj(states), at))
                 for at in (la.encoder_attn for la in decoder.layers)]
        logp = np.zeros(len(seqs))
        node = np.zeros(len(seqs), dtype=int)   # prefix of each sequence
        # The prefixes of a given length: last token and shorter prefix.
        tokens, parent = [self.start], [0]
        past = [None] * len(decoder.layers)     # keys and values
        for depth in range(max(map(len, seqs))):
            h = decoder.embed_tokens(torch.tensor(tokens))
            pos = decoder.embed_positions
            if decoder.config.use_learned_position_embeddings:
                h = h + pos.weight[depth + pos.offset]
            else:
                h = h + pos.weights[depth + pos.padding_idx + 1]
            if decoder.layernorm_embedding is not None:
                h = decoder.layernorm_embedding(h)
            for i, layer in enumerate(decoder.layers):
                att = layer.self_attn
                q, k, v = (heads(f(h[:, None]), att)
                           for f in (att.q_proj, att.k_proj, att.v_proj))
                if past[i] is not None:
                    k, v = (torch.cat([old[parent], new], dim=2)
                            for old, new in zip(past[i], (k, v)))
                past[i] = k, v
                x = attention(q, k, v).transpose(1, 2).flatten(2)
                h = layer.self_attn_layer_norm(h + att.out_proj(x)[:, 0])
                att = layer.encoder_attn
                x = attention(heads(att.q_proj(h)[None], att), *cross[i])
                x = x.transpose(1, 2).flatten(2)
                h = layer.encoder_attn_layer_norm(h + att.out_proj(x)[0])
                x = layer.fc2(layer.activation_fn(layer.fc1(h)))
                h = layer.final_layer_norm(h + x)
            out = self.model.decoder.output_projection(h)
            out = out.float().log_softmax(-1)
            longer = {}
            for i, seq in enumerate(seqs):
                if len(seq) > depth:
                    logp[i] += out[node[i], seq[depth]].item()
                if len(seq) > depth + 1:
                    node[i] = longer.setdefault((node[i], seq[depth]),
                                                len(longer))
            parent = [n for n, _ in longer]
            tokens = [t for _, t in longer]
        return logp


# ---------------------------------------------------------------------------
# Matching

class References:
    """What the students of the list are known to have written."""

    def __init__(self, store: Store, students):
        self.n = len(students)
        self.known = 0                              # number of students
        self.owner, self.seq = ([], []), ([], [])   # for Nom and Prénom
        for k, crops in enumerate(store.crops_of(students)):
            self.known += len(crops) > 0
            for crop, field in crops:
                seq = handwriting.features(store.image(crop))
                if seq is not None:
                    self.owner[field].append(k)
                    self.seq[field].append(seq)

    def score(self, field, img):
        """Evidence for each student; 0 for those never seen."""
        score = np.zeros(self.n)
        seq = handwriting.features(img)
        if seq is None or not self.seq[field]:
            return score
        ratio = handwriting.log_ratio(
            handwriting.distances(seq, self.seq[field]))
        owner = np.array(self.owner[field])
        best = np.full(self.n, -np.inf)     # the most similar sample counts
        np.maximum.at(best, owner, ratio)
        score[owner] = best[owner]
        return score


def score_copy(crops, students, reader, refs: References):
    """The score of each student for a copy."""
    total = np.zeros(len(students))
    names = [s.nom for s in students], [s.prenom for s in students]
    for pair in crops:
        for field, img in enumerate(pair):
            if img is not None:
                total += reader.score(img, names[field])
                total += refs.score(field, img)
    return total


def assign(scores):
    """One student at most per copy, and conversely.  Return for each copy the
    index of the student, or None if none is plausible any more."""
    from scipy.optimize import linear_sum_assignment
    n = len(scores)
    best = scores.max(axis=1, keepdims=True)
    # One more column per copy: "someone else".
    nobody = np.where(np.eye(n, dtype=bool), best - MAX_DROP, best - 1e6)
    _, col = linear_sum_assignment(np.hstack([scores, nobody]), maximize=True)
    return [int(c) if c < scores.shape[1] else None for c in col]


# ---------------------------------------------------------------------------
# Results

COLUMNS = ["file", "copy", "first page", "last page", "Nom", "Prénom",
           "matricule", "status", "score", "lead"] \
    + [f"{c} {k}" for k in (2, 3) for c in ("Nom", "Prénom", "matricule")]
# Values of "status":
SURE, DOUBTFUL, CONFIRMED = "sure", "doubtful", "confirmed"


def read_results(path):
    if not Path(path).exists():
        return []
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def write_results(path, rows):
    """Replace the file at once, so as never to lose the previous one."""
    tmp = Path(f"{path}.tmp")
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, COLUMNS)
        w.writeheader()
        w.writerows(rows)
    os.replace(tmp, path)


def set_student(row, student, suffix=""):
    values = student if student is not None else ("", "", "")
    for c, v in zip(("Nom", "Prénom", "matricule"), values):
        row[c + suffix] = v


def get_student(row, suffix=""):
    return Student(*(row[c + suffix] for c in ("Nom", "Prénom", "matricule")))


def match(args):
    students = read_students(args.students)
    folder = args.output.resolve().parent
    files = [os.path.relpath(p.resolve(), folder) for p in args.pdfs]
    old = read_results(args.output)
    if not args.force and any(r["file"] in files and r["status"] == CONFIRMED
                              for r in old):
        sys.exit(f"{args.output} has confirmed results for these files: use "
                 + "--force to replace them")
    todo = [list_copies(p, args.pages) for p in args.pdfs]
    refs = References(Store(args.store), students)
    print(f"{len(students)} students, {refs.known} with a known handwriting")
    reader = TrOCR(args.model)

    rows = [r for r in old if r["file"] not in files]
    for pdf, file, copies in zip(args.pdfs, files, todo):
        crops, scores = [], []
        for copy in copies:
            crops.append(copy_crops(copy))
            scores.append(score_copy(crops[-1], students, reader, refs))
            print(f"\r{pdf.name}: {copy.number}/{len(copies)}", end="",
                  flush=True)
        scores = np.array(scores)
        count = {SURE: 0, DOUBTFUL: 0}
        for copy, crop, score, who in zip(copies, crops, scores,
                                          assign(scores)):
            row = dict.fromkeys(COLUMNS, "")
            row.update({"file": file, "copy": copy.number,
                        "first page": copy.pages[0],
                        "last page": copy.pages[1], "status": DOUBTFUL})
            if crop:
                order = [int(k) for k in np.argsort(-score)]
                if who is None:
                    others = order
                else:
                    others = [k for k in order if k != who]
                    lead = (score[who] - score[others[0]] if others
                            else math.inf)
                    if lead >= args.lead:
                        row["status"] = SURE
                    set_student(row, students[who])
                    row["score"] = f"{score[who]:.1f}"
                    row["lead"] = f"{lead:.1f}"
                for suffix, k in zip((" 2", " 3"), others):
                    set_student(row, students[k], suffix)
            count[row["status"]] += 1
            rows.append(row)
        print(f": {count[SURE]} sure, {count[DOUBTFUL]} doubtful")
        write_results(args.output, rows)    # do not lose hours of work
    print(f"Results in {args.output}; to check them:\n"
          + f"  {Path(sys.argv[0]).name} review {args.students} "
          + f"-r {args.output}")


# ---------------------------------------------------------------------------
# Review by the user, in a browser

STYLE = """
body { font-family: sans-serif; max-width: 70em; margin: 1em auto; }
.copy { border: 1px solid #aaa; border-radius: 6px; padding: 0.6em;
        margin: 0.6em 0; }
.copy.done { background: #e8f5e9; }
.copy img { height: 45px; margin-right: 1em; vertical-align: middle; }
.copy p { margin: 0.5em 0 0 0; }
.error { color: #b00020; font-weight: bold; }
footer { position: sticky; bottom: 0; background: white; padding: 0.8em 0;
         border-top: 1px solid #aaa; }
"""

SCRIPT = """
function tick(id) {
  for (const c of document.querySelectorAll('#' + id + ' [type=checkbox]'))
    c.checked = true;
}
"""


class Review:
    """The copies to check and what the user answers."""

    def __init__(self, students, results, store):
        self.students = students
        self.results = Path(results)
        self.store = store
        self.rows = read_results(results)
        if not self.rows:
            sys.exit(f"No results in {results}: run identify.py match first")
        self.crops = [copy_crops(Copy(
            str(self.results.resolve().parent / r["file"]), int(r["copy"]),
            (int(r["first page"]), int(r["last page"])))) for r in self.rows]

    def _options(self, row):
        """The possible students, starting with the most likely ones."""
        found = get_student(row)
        likely = [s for s in dict.fromkeys(
            get_student(row, suffix) for suffix in ("", " 2", " 3"))
            if s in self.students]
        rest = sorted((s for s in self.students if s not in likely),
                      key=lambda s: name_key(s.nom, s.prenom))
        nobody = "" if found in self.students else " selected"
        return ("".join(self._option(s, s == found) for s in likely)
                + f'<option value="-1"{nobody}>— not in the list, or '
                + "illegible —</option><hr>"
                + "".join(self._option(s) for s in rest))

    def _option(self, student, selected=False):
        return (f'<option value="{self.students.index(student)}"'
                + (" selected" if selected else "")
                + f">{html.escape(str(student))}</option>")

    def _copy(self, i):
        row = self.rows[i]
        images = "<br>".join("".join(
            '<img alt="" src="data:image/png;base64,'
            + base64.b64encode(to_png(img)).decode() + '">'
            for img in pair if img is not None) for pair in self.crops[i])
        done = row["status"] == CONFIRMED
        lead = f", lead {row['lead']}" if row["lead"] else ""
        return (
            f'<div class="copy{" done" if done else ""}">'
            + (images or "<em>No name found on this copy.</em>")
            + f'<p><select name="s{i}">{self._options(row)}</select> '
            + f'<label><input type="checkbox" name="c{i}"> '
            + ("confirm again" if done else "confirmed") + "</label> — "
            + html.escape(f"{row['file']}, copy {row['copy']} (page "
                          + f"{row['first page']}){lead}") + "</p></div>")

    def page(self):
        parts = []
        for status, title in (
                (DOUBTFUL, "Doubtful copies"), (SURE, "Sure copies"),
                (CONFIRMED, "Copies already confirmed")):
            ids = [i for i, r in enumerate(self.rows) if r["status"] == status]
            if ids:
                # Everything may be ticked at once, except what is doubtful.
                button = "" if status != SURE else (
                    f' <button type="button" onclick="tick(\'{status}\')">'
                    + "I checked them all</button>")
                parts.append(f'<section id="{status}"><h2>{title} '
                             + f"({len(ids)}){button}</h2>"
                             + "".join(map(self._copy, ids)) + "</section>")
        return (
            "<h1>Who wrote these names?</h1><p>Choose the right student and "
            "tick “confirmed”. Only the copies that are ticked are saved, and "
            "their handwriting is remembered for the next exams.</p>"
            f'<form method="post">{"".join(parts)}<footer>'
            '<button type="submit">Save and quit</button> <label><input '
            'type="checkbox" name="twice"> several copies of the same file '
            "may belong to the same student</label></footer></form>")

    def save(self, form):
        """Save the answers.  Return a list of errors (nothing is then saved)
        and the number of copies confirmed."""
        chosen = {}
        for i in range(len(self.rows)):
            if f"c{i}" in form:
                k = int(form[f"s{i}"])
                chosen[i] = self.students[k] if k >= 0 else None
        if "twice" not in form:
            seen, errors = {}, []
            for i, row in enumerate(self.rows):
                if i in chosen:
                    s = chosen[i]
                elif row["status"] == CONFIRMED and (row["Nom"]
                                                     or row["Prénom"]):
                    s = get_student(row)
                else:
                    continue
                if s is None:
                    continue
                if (row["file"], s) in seen:
                    errors.append(f"{s}: copies {seen[row['file'], s]} and "
                                  + f"{row['copy']} of {row['file']}")
                seen[row["file"], s] = row["copy"]
            if errors:
                return errors, 0
        for i, student in chosen.items():
            row = self.rows[i]
            if student is None or student != get_student(row):
                row["score"] = row["lead"] = ""
            set_student(row, student)
            row["status"] = CONFIRMED
            if student is not None:
                self.store.add(student, self.crops[i])
        write_results(self.results, self.rows)
        return [], len(chosen)


def serve(review: Review, open_browser=True):
    """Show the page until the answers are saved.  It is only accessible from
    this computer and to those who know its (random) address."""
    path = "/" + secrets.token_urlsafe(16)

    class Handler(BaseHTTPRequestHandler):
        def reply(self, body, status=200):
            data = ("<!DOCTYPE html><html lang=en><meta charset=utf-8>"
                    + f"<title>identify.py</title><style>{STYLE}</style>"
                    + f"<script>{SCRIPT}</script>{body}").encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path == path:
                self.reply(review.page())
            else:
                self.reply("Not found", 404)

        def do_POST(self):
            if self.path != path:
                self.reply("Not found", 404)
                return
            body = self.rfile.read(int(self.headers["Content-Length"]))
            form = dict(urllib.parse.parse_qsl(body.decode()))
            errors, n = review.save(form)
            if errors:
                self.reply("<h1>Nothing was saved</h1><p class=error>Same "
                           "student for several copies of a file:</p><ul><li>"
                           + "<li>".join(map(html.escape, errors))
                           + "</ul><p>Go back to the previous page to correct "
                           "this, or to tick that it is normal.</p>")
            else:
                self.reply(f"<h1>{n} copies confirmed</h1>"
                           "<p>You can close this page.</p>")
                self.server.confirmed = n

        def log_message(self, *_):
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        server.confirmed = None
        url = f"http://127.0.0.1:{server.server_port}{path}"
        print(f"Check the copies on {url} (Ctrl-C to give up)", flush=True)
        if open_browser:
            webbrowser.open(url)
        while server.confirmed is None:
            server.handle_request()
    return server.confirmed


def review(args):
    students = read_students(args.students)
    rev = Review(students, args.results, Store(args.store))
    try:
        n = serve(rev, not args.no_browser)
    except KeyboardInterrupt:
        sys.exit("\nNothing was saved")
    left = sum(r["status"] == DOUBTFUL for r in rev.rows)
    print(f"{n} copies confirmed, {left} doubtful ones left")


# ---------------------------------------------------------------------------

def manage_store(args):
    store = Store(args.store)
    if args.forget_before:
        n = store.forget_before(args.forget_before.isoformat())
        print(f"{n} images deleted")
    n, people, first, last = store.summary()
    print(f"{store.path}: {n} images of {people} students"
          + (f", from {first} to {last}" if n else ""))


def download(args):
    os.environ["HF_HUB_OFFLINE"] = "0"
    from huggingface_hub import snapshot_download
    print(snapshot_download(MODEL % args.model,
                            ignore_patterns=["*.h5", "*.msgpack"]))


def main():
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(required=True, metavar="COMMAND")

    def command(name, function, doc):
        p = sub.add_parser(name, help=doc, description=doc)
        p.set_defaults(run=function)
        return p

    def store_option(p):
        p.add_argument("--store", type=Path, default=default_store(),
                       help="known handwritings (default: %(default)s)")

    def model_option(p):
        p.add_argument("--model", choices=["base", "large"], default="large",
                       help="TrOCR model (default: %(default)s)")

    p = command("match", match, "find the students who wrote the copies")
    p.add_argument("students", type=Path, help="class list (CSV)")
    p.add_argument("pdfs", nargs="+", type=Path, help="scanned copies")
    p.add_argument("-o", "--output", type=Path, default=Path("identified.csv"),
                   help="results (default: %(default)s)")
    p.add_argument("--pages", type=int,
                   help="pages per copy (default: according to the file name)")
    p.add_argument("--lead", type=float, default=SURE_LEAD,
                   help="lead over the second student for a copy to be sure "
                   + "(default: %(default)s)")
    p.add_argument("--force", action="store_true",
                   help="replace the results even if they are confirmed")
    model_option(p)
    store_option(p)

    p = command("review", review, "check the results and learn from them")
    p.add_argument("students", type=Path, help="class list (CSV)")
    p.add_argument("-r", "--results", type=Path,
                   default=Path("identified.csv"),
                   help="written by match (default: %(default)s)")
    p.add_argument("--no-browser", action="store_true",
                   help="only print the address of the page")
    store_option(p)

    p = command("store", manage_store, "describe or clean the store")
    p.add_argument("--forget-before", type=datetime.date.fromisoformat,
                   metavar="YYYY-MM-DD", help="delete what is older")
    store_option(p)

    p = command("download", download, "download the model (only once)")
    model_option(p)

    args = ap.parse_args()
    args.run(args)


if __name__ == "__main__":
    main()
