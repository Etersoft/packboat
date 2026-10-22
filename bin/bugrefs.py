"""ALT Bugzilla references of a %changelog the way girar reads them (gb/gb-x-parse-bugs-from-changelog).

girar closes a bug (RESOLVED FIXED at the task commit) when one pair of parentheses on one line holds
nothing but: an optional "Author;", then "closes", "alt" or "alt bug", an optional ":", then numbers
separated by commas or spaces, each with an optional '#'. Case-insensitive:
    (closes: #N)  (Closes: N, M)  (ALT #N, #M)  (ALT#N)  (ALT bug N)  (alt bug: #N)  (ALT: N)
Not recognized (the bug stays open): no parentheses, other words inside them ("bug", "and", "fixes",
"thanks"), "altbug", a reference wrapped onto the next line.

girar reads every entry newer than the release in the target repository (a new package: the last
3 months), for a removal task — the task message.
"""

import re

SEGMENT = re.compile(r'\([^()\n]*\)')
GIRAR = re.compile(r'\(([^;:#()]+;)?\s*(closes|alt(\s+bug)?)\s*:?\s*((#?\d+[,\s]*)+)\)', re.I)
# Meant to close a bug: "closes", parentheses opening with a bug reference ("(altbug #N)", "(ALT #N and #M)"),
# a reference wrapped onto the next line; checked against GIRAR to report what the robot misses.
CLOSING = re.compile(r'\b(?:closes\s*:?|close\s*:)\s*(?:alt\s*|bugs?\s*)*#?\d+'
                     r'|\((?:[^();]*;)?\s*(?:alt\s*bugs?|altbug|alt)\s*:?\s*#?\d+[^()]*\)'
                     r'|\((?:[^()]*;)?\s*(?:closes|alt)\b[^()]*$', re.I)
# A mention of an ALT bug ("see ALT bug N", "altbug #N"): girar leaves it open, which may be intended.
MENTION = re.compile(r'\b(?:alt\s*bugs?|altbug)\b\s*:?\s*#?\d+|\balt\s*:?\s*#\d+', re.I)


def ids(text):
    """Bug ids girar closes by TEXT (changelog entries or a task message), in order, without repeats."""
    found = []
    for segment in SEGMENT.findall(text):
        match = GIRAR.fullmatch(segment)
        if match:
            found += [int(n) for n in re.findall(r'\d+', match[4]) if int(n) not in found]
    return found


def unrecognized(text, pattern=CLOSING):
    """[(line number, line)] of TEXT with a PATTERN reference outside the form girar recognizes:
    CLOSING - meant to close a bug, but the bug stays open; MENTION - an ALT bug girar does not close."""
    result = []
    for number, line in enumerate(text.splitlines(), 1):
        rest = SEGMENT.sub(lambda m: '' if GIRAR.fullmatch(m[0]) else m[0], line)
        if pattern.search(rest):
            result.append((number, line))
    return result
