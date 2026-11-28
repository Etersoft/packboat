#!/usr/bin/env python3
"""Offline checks: bugrefs reads bug references exactly like girar (gb/gb-x-parse-bugs-from-changelog)."""

from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
import unittest

import bugrefs

# gb/tests/parse-bugs-from-changelog.{test,out} of girar.git
GIRAR_TEST = '''(Closes: 1) (closes 2)
(cLoSeS : #17, #18)
- Does not matter (closes: #19,#20,#21).
- Not important (Closes: 22, #23, 24, #25).
(ALT#1234)
(  cLoSeS : #176  )
( ALT 1)
(ALT BUG 0)
(alt bug #16)

(alt: #17)
(Girar Builder; closes: #13579)
(Wrong #Author; closes: #24680)
- something: Fixed bugs.
'''
GIRAR_OUT = [1, 2, 17, 18, 19, 20, 21, 22, 23, 24, 25, 1234, 176, 1, 0, 16, 17, 13579]

RECOGNIZED = ['- fix (closes: #101)', '- fix (ALT bug #102)', '- fix (ALT #103, #104)', '- fix (ALT#116)',
              '- fix (Closes: 114)', '- fix (ALT bug: 201)', '- fix (alt bug:204)', '- fix (ALT bug : 206)',
              '- fix (ALT: #205)', '- fix (closes: #117) (closes: #118)']
MISSED = ['- fix closes: #107', '- fix (closes: bug 108)', '- fix (closes alt #109)',
          '- fix (closes: #110 and #111)', '- fix (closes: #112; thanks to X)', '- fix, long line (closes:',
          '- fix (ALT #1 and #2)', '- fix, closes #20024', '- fix (close: #5)', '- fix (altbug #105)',
          '- fix (ALTBUG#53351)']
MENTIONS = ['- fix according ALT bug #106', '- workaround (see ALT bug 43533)', '- fix ALT #25782',
            '- fixed (fixed BGO #1560312/ALT #34800)']
PLAIN = ['- close 2 file descriptors', '- build for ALT p11', '- (ALT Linux revision)',
         '- fix crash (upstream #123)', '- (GNOME Bugzilla #583502)', '- security fixes:']


# gb/tests/parse-vulns-from-changelog.{test,out} of girar.git
VULN_TEST = '''- FIXES
- Fixes:
  + CVE-2017-5376: Use-after-free in XSL
- (fixes CVE-1111-1111, BBBBBB, OVE-11111111-1111 BDU:1111-11111, MFSA-1111-11)
- fixes\x20\x20
  CVE-2017-5380: Potential use-after-free during DOM manipulations
  + (fixes OVE-99999999-9999)
  + CVE-2017-9999
- (fIxEs CVE-2222-2222 XXXX , YYYY and CVE-2222-2222) (fixed OVE-22222222-2222)
- fixed
- fixed
  + BDU:2222-22222


- Updated to 2.6.32-642.13.1.el6 (fixes CVE-3333-3333,
  , ,

  CVE-3333-3333).

(fixes MFSA-5555-55) (fixes
BDU:5555-55555)

- fixes
  + (fixes CVE-4444-4444 XXXX

(by ldv@; fixes CVE-2017-5715,) (by\x20
    glebfm@,   fixes
                CVE-2017-5754)
'''
VULN_OUT = ['CVE-2017-5376', 'CVE-1111-1111', 'OVE-11111111-1111', 'BDU:1111-11111', 'MFSA-1111-11', 'CVE-2017-5380',
            'OVE-99999999-9999', 'CVE-2017-9999', 'CVE-2222-2222', 'CVE-2222-2222', 'OVE-22222222-2222',
            'BDU:2222-22222', 'CVE-3333-3333', 'CVE-3333-3333', 'MFSA-5555-55', 'BDU:5555-55555', 'CVE-4444-4444',
            'CVE-2017-5715', 'CVE-2017-5754']


class BugRefs(unittest.TestCase):
    def test_girar_vectors(self):
        expected = list(dict.fromkeys(GIRAR_OUT))
        self.assertEqual(bugrefs.ids(GIRAR_TEST), expected)

    def test_recognized(self):
        for line in RECOGNIZED:
            with self.subTest(line=line):
                self.assertTrue(bugrefs.ids(line))
                self.assertEqual(bugrefs.unrecognized(line), [])

    def test_missed(self):
        for line in MISSED:
            with self.subTest(line=line):
                self.assertEqual(bugrefs.ids(line), [])
                self.assertEqual(bugrefs.unrecognized(line), [(1, line)])

    def test_mentions(self):
        for line in MENTIONS:
            with self.subTest(line=line):
                self.assertEqual(bugrefs.ids(line), [])
                self.assertEqual(bugrefs.unrecognized(line), [])
                self.assertEqual(bugrefs.unrecognized(line, bugrefs.MENTION), [(1, line)])
        for line in RECOGNIZED:
            self.assertEqual(bugrefs.unrecognized(line, bugrefs.MENTION), [])

    def test_wrapped(self):
        self.assertEqual(bugrefs.ids('- fix (closes:\n  #113)'), [])
        self.assertEqual(bugrefs.unrecognized('- fix (closes:\n  #113)'), [(1, '- fix (closes:')])

    def test_girar_vuln_vectors(self):
        self.assertEqual(bugrefs.vulns(VULN_TEST)[0], list(dict.fromkeys(VULN_OUT)))

    def test_vuln_formats(self):
        fixed, mentioned = bugrefs.vulns('- security fixes:\n  + CVE-2026-1111: fix a.\n')
        self.assertEqual((fixed, mentioned), ([], ['CVE-2026-1111']))
        fixed, _ = bugrefs.vulns('- Fixes:\n  + CVE-2026-1111, BDU:2026-12345: fix a.\n  + CVE-2026-2222: fix b.\n')
        self.assertEqual(fixed, ['CVE-2026-1111', 'CVE-2026-2222'])

    def test_plain(self):
        for line in PLAIN:
            with self.subTest(line=line):
                self.assertEqual(bugrefs.ids(line), [])
                self.assertEqual(bugrefs.unrecognized(line), [])


if __name__ == '__main__':
    unittest.main()
