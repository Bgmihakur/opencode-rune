# Journal

Records are JSON lines with id and amount integers. recover() returns valid records and truncates a corrupt trailing line; corrupt non-trailing lines raise ValueError.
