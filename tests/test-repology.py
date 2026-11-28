#!/usr/bin/env python3
"""Offline tests of the name choice in bin/repology.py (no network: Repology answers are fixtures)."""
from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(BIN))
import repology  # noqa: E402


def pkg(repo, src, version='1.0', status='newest', binname=None):
    return {'repo': repo, 'srcname': src, 'binname': binname, 'version': version, 'status': status}


# Repology joins certbot and acme into one project
CERTBOT = [pkg('altsisyphus', 'certbot'), pkg('altsisyphus', 'python3-module-acme'),
           pkg('fedora_rawhide', 'certbot'), pkg('fedora_44', 'certbot', '0.9', 'outdated'),
           pkg('debian_unstable', 'python-acme', '0.5', 'legacy'), pkg('debian_unstable', 'python-acme', '1.0'),
           pkg('debian_unstable', 'python-certbot'), pkg('aur', 'python-acme-git'), pkg('aur', 'python-acme'),
           pkg('rosa_2019_1', 'python-acme', '0.3', 'outdated'), pkg('rosa_13', 'python-acme'),
           pkg('ubuntu_26_10_proposed', 'python-acme', '2.0'), pkg('ubuntu_26_04', 'python-acme')]


class NamesTest(unittest.TestCase):
    def test_best_match_per_family(self):
        with patch.object(repology, 'by_package', return_value=CERTBOT):
            how, found = repology.names('python3-module-acme')
        self.assertEqual(how, 'Sisyphus srcname')
        self.assertEqual((found['debian']['srcname'], found['debian']['version']), ('python-acme', '1.0'))  # not legacy
        self.assertEqual(found['aur']['srcname'], 'python-acme')  # not the -git variant
        self.assertEqual(found['rosa']['repo'], 'rosa_13')  # ROSA 13 is newer than 2019.1
        self.assertEqual(found['ubuntu']['repo'], 'ubuntu_26_04')  # proposed only when nothing else
        self.assertFalse(found['fedora']['exact'])  # only certbot there: flagged
        self.assertTrue(found['debian']['exact'])

    def test_alt_falls_back_to_language_project(self):
        projects = {'python:yarl': [pkg('altsisyphus', 'python3-module-yarl'), pkg('debian_unstable', 'yarl')]}
        with patch.object(repology, 'by_package', return_value=[pkg('debian_unstable', 'yarl')]), \
                patch.object(repology, 'by_project', side_effect=lambda p: projects.get(p, [])):
            self.assertEqual(repology.alt('yarl', 'debian'), ['python3-module-yarl'])
            self.assertEqual(repology.alt('python3-yarl', 'debian', binary=True), ['python3-module-yarl'])
            self.assertEqual(repology.alt('nothing', 'debian'), [])

    def test_alt_prefers_matching_name(self):
        found = [pkg('altsisyphus', 'openssl3'), pkg('altsisyphus', 'openssl1.1'), pkg('altsisyphus', 'zstd')]
        with patch.object(repology, 'by_package', return_value=found):
            self.assertEqual(repology.alt('zstd', 'arch'), ['zstd', 'openssl1.1', 'openssl3'])


class RequestsTest(unittest.TestCase):
    def test_known_srcname_skips_the_project_lookup(self):
        with patch.object(repology, '_known', return_value=CERTBOT), \
                patch.object(repology, 'by_package', return_value=CERTBOT) as package, \
                patch.object(repology, 'by_project') as project:
            self.assertEqual(repology.packages('certbot'), ('Sisyphus srcname', CERTBOT))
        package.assert_called_once()
        project.assert_not_called()

    def test_unknown_srcname_asks_both(self):
        with patch.object(repology, '_known', return_value=None), \
                patch.object(repology, 'by_package', return_value=[]), \
                patch.object(repology, 'by_project', return_value=CERTBOT) as project:
            self.assertEqual(repology.packages('certbot'), ('project certbot', CERTBOT))
        project.assert_called_once_with('certbot')

    def test_empty_answer_is_kept_a_week(self):
        calls = []
        with patch.object(repology.cache, 'status', return_value=(True, [], False, False)), \
                patch.object(repology.cache, 'cached', side_effect=lambda *a, **k: calls.append(k['ttl'])):
            repology._cached('project-nothing', lambda: [])
        self.assertEqual(calls, [repology.EMPTY_TTL])

    def test_dump_keeps_only_used_fields(self):
        class P:
            def model_dump(self):
                return {'repo': 'arch', 'srcname': 'x', 'version': '1', 'summary': 'long', 'licenses': ['MIT']}
        self.assertEqual(repology._dump([P()]), [{'repo': 'arch', 'srcname': 'x', 'version': '1'}])


if __name__ == '__main__':
    unittest.main()
