"""Bug and vulnerability references of a %changelog the way girar reads them.

Bugs (gb/gb-x-parse-bugs-from-changelog):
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


# Vulnerabilities (Vulnerability_Policy on altlinux.org, girar gb/gb-x-parse-vulns-from-changelog): girar
# reports to vulnzilla every identifier the changelog mentions, as "Fix" only when written as
#     (Fixes: CVE-N, CVE-M)           parentheses, optional "by user@; ", "fixes"/"fixed", optional ":"
# or as the block
#     - Fixes:                        "- fixes"/"- fixed" alone on the line, optional ":"
#       + CVE-N: description          indented lines, the first identifier first after "+"/"*"
# Other identifiers (GHSA) girar ignores; ALT errata registers any identifier of the changelog.
VULN_ID = re.compile(r'CVE-\d{4}-\d{4,}|MFSA[-\s]+\d{4}-\d{2}|OVE-\d{8}-\d{4}|BDU:\d{4}-\d{5}', re.I)
VULN_BLOCK = re.compile(r'- fixe[ds][:\s]*$', re.I)
VULN_ITEM = re.compile(r'\s+[\s!-/:-@\[-`{-~]*([A-Za-z0-9!-/:-@\[-`{-~]+)')
VULN_OPEN = re.compile(r'\((by\s*|fixe[ds])', re.I)
VULN_START = re.compile(r'\((by\s+[A-Za-z0-9]+@[!-/:-@\[-`{-~]+\s+)?fixe[ds]', re.I)


class _End(Exception):
    pass


def vuln_tokens(string):
    """Identifiers of a list like girar's print_string: split by ",", "and" and spaces."""
    string = re.sub('and', ' ', string.replace(',', ' '), flags=re.I)
    return [token for token in string.split() if VULN_ID.fullmatch(token)]


def vulns(text):
    """(fixed, mentioned): vulnerability ids girar reports as Fix and every id the TEXT mentions, in order.
    A line-by-line port of the gawk script (its getline consumes lines, so odd old entries match it too)."""
    lines = iter(text.splitlines())
    fixed = []

    def getline():
        try:
            return next(lines)
        except StopIteration:
            raise _End from None

    def scan_short(line):
        while VULN_OPEN.search(line):
            string = line[VULN_OPEN.search(line).start():]
            while not VULN_START.search(string):
                try:
                    line = getline()
                except _End:
                    fixed.extend(vuln_tokens(string))
                    raise
                string += ' ' + line
            string = string[VULN_START.search(string).start():]
            while ')' not in string:
                try:
                    line = getline()
                except _End:
                    fixed.extend(vuln_tokens(string))
                    raise
                string += ' ' + line
            end = string.index(')')
            line = string[end + 1:]
            fixed.extend(vuln_tokens(string[:end]))

    try:
        for line in lines:
            while VULN_BLOCK.match(line):
                line = getline()
                while VULN_ITEM.match(line):
                    fixed.extend(vuln_tokens(re.sub(':$', '', VULN_ITEM.match(line)[1])))
                    scan_short(line)
                    line = getline()
            scan_short(line)
    except _End:
        pass
    mentioned = [m[0] for m in VULN_ID.finditer(text)]
    return list(dict.fromkeys(fixed)), list(dict.fromkeys(mentioned))
