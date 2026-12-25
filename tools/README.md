# Various tools to work with tests, exams,...

- [tests.py](tests.py) to make separate PDF files and send them from a
  TeX file with `\generatetestsfromCSV` and a companion CSV file.
- [mathelem.py](mathelem.py) takes a list of PDF files, one per
  question, and a CSV file listing the students and their marks, and
  build a PDF for each student.  If an `.ini` file containing the
  template message, it can also send the appropriate file to each
  student.
- [anonymize.py](anonymize.py) erases the handwritten names from the
  scanned copies made with `tests.cls`.
- [identify.py](identify.py) finds which students of a CSV list wrote
  the scanned copies, from their handwritten names.  It remembers the
  handwriting of the copies you confirm, in
  `~/.local/share/umons-tests/`, to do better on the next exams.  The
  students who are not in the list can be added to it when you review
  the results.  It requires [uv](https://docs.astral.sh/uv/), which
  installs the rest.
