# Various tools to work with tests, exams,...

- [tests.py](tests.py) to make separate PDF files and send them from a
  TeX file with `\generatetestsfromCSV` and a companion CSV file.
- [mathelem.py](mathelem.py) takes a list of PDF files, one per
  question, and a CSV file listing the students and their marks, and
  build a PDF for each student.  If an `.ini` file containing the
  template message, it can also send the appropriate file to each
  student.
