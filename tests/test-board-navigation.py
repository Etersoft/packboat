#!/usr/bin/env python3
"""Offline route and browser checks: python3 scripts/test-board-navigation.py.

Browser checks need selenium, chromium and chromedriver; otherwise they are skipped.
The local fixture serves the real handlers/pages without accessing board state.
"""
from collections import Counter
from html.parser import HTMLParser
from http.server import ThreadingHTTPServer
import settings
import importlib.util
import json
from pathlib import Path
import shutil
import tempfile
import threading
import unittest
from urllib.parse import urlsplit
from urllib.request import urlopen

spec = importlib.util.spec_from_file_location('board', Path(__file__).with_name('review-board.py'))
board = importlib.util.module_from_spec(spec)
spec.loader.exec_module(board)

try:
    from selenium import webdriver
    from selenium.webdriver.chrome.service import Service
    from selenium.webdriver.common.by import By
    from selenium.webdriver.common.keys import Keys
    from selenium.webdriver.support.ui import Select, WebDriverWait
except ImportError:
    webdriver = None


class FixtureHandler(board.Handler):
    visits = Counter()

    def do_GET(self):
        path = urlsplit(self.path).path
        self.visits[path] += 1
        fixtures = {
            '/api/state': dict(review=[], other=[], committed=[], decisions=[],
                               allowed={}, updated='fixture', build='fixture'),
            '/api/queue': {'groups': [{'status': 'ready', 'items': [
                dict(name='sample-package', current='1', target='2', status='ready')]}]},
            '/api/my-bugs': {'bugs': [dict(id=42, component='sample-package',
                                          summary='Sample failure', status='NEW')],
                             'requested': {}, 'review': {}, 'maintainer': 'test'},
            '/api/work': {'work': []},
            '/api/agents': [],
            '/api/events': {'events': []},
            '/api/watch': {'watching': True, 'agent': 'test'},
            '/api/quota': {'quotas': []},
            # Navigation preferences also work when privileged actions are disabled.
            '/api/whoami': {'kerberos': True, 'authenticated': False, 'allowed': False},
        }
        if path.startswith('/api/'):
            return self.send(200, fixtures.get(path, {}))
        if path == '/head-only':
            # Execute the real shared head without any body navigation script.
            return self.send(200, (board.PAGE.split('</head>')[0] + '</head><body></body></html>').encode(),
                             'text/html; charset=utf-8')
        return super().do_GET()


class NavigationParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'a' and 'tab' in attrs.get('class', '').split():
            self.links.append(attrs)


class BoardNavigation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(('127.0.0.1', 0), FixtureHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = 'http://127.0.0.1:' + str(cls.server.server_port)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def test_all_navigation_routes(self):
        for path, label, _ in board.NAV_TABS:
            with self.subTest(path=path), urlopen(self.url + path) as response:
                self.assertEqual(response.status, 200)
                html = response.read().decode()
                parser = NavigationParser()
                parser.feed(html)
                self.assertEqual([a['href'] for a in parser.links],
                                 [p for p, _, _ in board.NAV_TABS])
                active = [a for a in parser.links if a.get('aria-current') == 'page']
                self.assertEqual([(a['href'], a['aria-label']) for a in active], [(path, label)])
                self.assertNotIn('@@NAV', html)
                for link in parser.links:
                    self.assertTrue(link['aria-label'])
                    self.assertTrue(link['title'])
                if path in ('/updates', '/bugs'):
                    self.assertIn(f'data-view="{path[1:]}"', html)
                    self.assertIn('<title>Packboat · ' + label + '</title>', html)


@unittest.skipUnless(webdriver and shutil.which('chromium') and shutil.which('chromedriver'),
                     'selenium, chromium and chromedriver are needed for browser checks')
class BrowserNavigation(BoardNavigation):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        temp_root = settings.tmp_dir()
        temp_root.mkdir(parents=True, exist_ok=True)
        cls.profile = tempfile.TemporaryDirectory(prefix='board-navigation-', dir=temp_root)
        options = webdriver.ChromeOptions()
        options.binary_location = shutil.which('chromium')
        for arg in ('--headless=new', '--no-sandbox', '--disable-dev-shm-usage',
                    '--no-proxy-server', '--user-data-dir=' + cls.profile.name):
            options.add_argument(arg)
        options.set_capability('goog:loggingPrefs', {'browser': 'ALL'})
        try:
            cls.browser = webdriver.Chrome(service=Service(shutil.which('chromedriver')), options=options)
        except Exception:
            cls.profile.cleanup()
            super().tearDownClass()
            raise
        cls.wait = WebDriverWait(cls.browser, 5)

    @classmethod
    def tearDownClass(cls):
        cls.browser.quit()
        cls.profile.cleanup()
        super().tearDownClass()

    def setUp(self):
        self.browser.execute_cdp_cmd('Emulation.clearDeviceMetricsOverride', {})
        self.browser.set_window_size(1280, 900)
        self.browser.get(self.url)
        self.browser.execute_script('localStorage.clear()')
        self.browser.refresh()
        self.wait.until(lambda b: b.execute_script('return !!document.documentElement.dataset.navMode'))
        self.browser.get_log('browser')

    def tearDown(self):
        errors = [entry['message'] for entry in self.browser.get_log('browser')
                  if entry['level'] == 'SEVERE']
        self.assertEqual(errors, [], '\n'.join(errors))

    def node(self, selector):
        return self.browser.find_element(By.CSS_SELECTOR, selector)

    def js(self, code):
        return self.browser.execute_script(code)

    def configure(self, mode, size=None):
        self.node('#nav-preferences').click()
        Select(self.node('#nav-mode')).select_by_value(mode)
        if size:
            Select(self.node('#nav-size')).select_by_value(size)
        self.node('#nav-settings button').click()
        self.assertFalse(self.node('#nav-settings').is_displayed())

    def test_settings_visible_entry_and_saved_appearance(self):
        # Discover settings as a user does, by visible text rather than a known ID.
        for mode, size in (('right', 'icons'), ('overlay', 'labels'), ('left', 'labels')):
            entry = self.browser.find_element(By.XPATH, '//button[normalize-space()="Настройки"]')
            self.assertTrue(entry.is_displayed())
            entry.click()
            self.assertEqual(self.node('#nav-settings h2').text, 'Настройки')
            self.assertEqual(self.node('#nav-settings h3').text, 'Внешний вид')
            fields = {label.text.splitlines()[0]: label.find_element(By.TAG_NAME, 'select')
                      for label in self.browser.find_elements(By.CSS_SELECTOR, '#nav-settings label')}
            self.assertEqual(set(fields), {'Боковое меню', 'Названия пунктов меню'})
            Select(fields['Боковое меню']).select_by_value(mode)
            Select(fields['Названия пунктов меню']).select_by_value(size)
            self.node('#nav-settings button').click()
            self.assertEqual(self.js('return document.activeElement.id'), 'nav-preferences')
            self.browser.refresh()
            self.assertEqual(self.js('return document.documentElement.dataset.navMode'), mode)
            self.assertEqual(self.js('return document.documentElement.dataset.navSize'), size)
            self.node('#nav-preferences').click()
            self.assertEqual(Select(self.node('#nav-mode')).first_selected_option.get_attribute('value'), mode)
            self.assertEqual(Select(self.node('#nav-size')).first_selected_option.get_attribute('value'), size)
            self.node('#nav-settings button').click()
        self.browser.execute_cdp_cmd('Emulation.setDeviceMetricsOverride',
                                     dict(width=390, height=844, deviceScaleFactor=1, mobile=True))
        self.assertEqual(self.node('#nav-preferences').text, 'Настройки')
        self.node('#nav-preferences').click()
        self.assertTrue(self.node('#nav-settings h3').is_displayed())
        self.assertTrue(self.js('return document.documentElement.scrollWidth <= innerWidth'))

    def test_home_and_dedicated_pages(self):
        self.assertFalse(self.node('#queue').is_displayed())
        self.assertFalse(self.node('#mybugs').is_displayed())
        self.assertTrue(self.node('#center').is_displayed())
        for route, block, rows, search in (
                ('/updates', '#queue', '#qlist', '#qf'),
                ('/bugs', '#mybugs', '#blist', '#bf')):
            self.node(f'.tab[href="{route}"]').click()
            self.wait.until(lambda b: 'sample-package' in self.node(rows).text)
            self.assertTrue(self.node(block).is_displayed())
            self.assertFalse(self.node('#center').is_displayed())
            self.node(search).send_keys('absent-package')
            self.assertIn('ничего не найдено', self.node(rows).text)
            self.node(search).clear()
            self.node(search).send_keys('sample')
            self.assertIn('sample-package', self.node(rows).text)
            self.assertTrue(self.js('return document.documentElement.scrollWidth <= innerWidth'))

    def test_sidebar_size_and_persistence(self):
        self.assertFalse(self.node('#nav-toggle').is_displayed())
        self.assertEqual(self.node('#nav-menu').get_attribute('role'), 'complementary')
        self.assertFalse(self.js('return document.querySelector("#nav-menu").matches(":modal")'))
        self.assertEqual(self.node('#nav-collapse').text, '')
        self.assertEqual(self.node('#nav-collapse').accessible_name, 'Свернуть меню')
        self.assertEqual(self.node('#nav-collapse').get_attribute('title'), 'Свернуть меню')
        self.assertEqual(self.node('#nav-collapse path').get_attribute('d'), 'm10 6-6 6 6 6m10-12-6 6 6 6')
        self.assertTrue(self.js('const b=document.querySelector("#nav-collapse").getBoundingClientRect(),h=document.querySelector(".nav-heading").getBoundingClientRect();return Math.abs(b.right-h.right)<1'))
        self.node('#nav-collapse').click()
        self.assertEqual(self.node('#nav-collapse').text, '')
        self.assertEqual(self.node('#nav-collapse').accessible_name, 'Развернуть меню')
        self.assertEqual(self.node('#nav-collapse').get_attribute('title'), 'Развернуть меню')
        self.assertFalse(self.node('.tab .nav-label').is_displayed())
        self.assertEqual(self.node('#nav-collapse').get_attribute('aria-expanded'), 'false')
        self.assertLess(self.node('#nav-menu').rect['width'], 100)
        self.node('.tab[href="/events"]').click()
        self.assertFalse(self.node('.tab .nav-label').is_displayed())
        self.assertEqual(self.node('.tab[aria-current="page"]').get_attribute('aria-label'), 'События')
        self.assertTrue(self.js('const a=document.querySelector(".tab[aria-current]").getBoundingClientRect(),n=document.querySelector("#nav-menu .tabs").getBoundingClientRect();return a.top >= n.top && a.bottom <= n.bottom'))
        self.node('#nav-collapse').click()
        self.assertTrue(self.node('.tab .nav-label').is_displayed())
        self.assertEqual(json.loads(self.js('return localStorage.rbNavigation'))['size'], 'labels')

    def test_pin_edges_and_full_width_toolbar(self):
        for edge in ('right', 'left'):
            self.node('#nav-pin-' + edge).click()
            self.assertTrue(self.js('const b=document.querySelector("#nav-collapse").getBoundingClientRect(),h=document.querySelector(".nav-heading").getBoundingClientRect();return Math.abs(b.right-h.right)<1'))
            self.assertEqual(self.js('return document.documentElement.dataset.navMode'), edge)
            self.assertFalse(self.node('#nav-toggle').is_displayed())
            menu, toolbar = self.node('#nav-menu').rect, self.node('.topbar').rect
            self.assertEqual(toolbar['x'], 0)
            self.assertEqual(toolbar['width'], self.js('return innerWidth'))
            self.assertGreaterEqual(menu['y'], toolbar['height'])
            self.assertTrue(self.js('return [...document.querySelectorAll("#nav-menu .tab")].every(a => a.scrollWidth <= a.clientWidth)'))
            padding = self.js('return getComputedStyle(document.body).padding' + edge.title())
            self.assertEqual(padding, str(int(menu['width'])) + 'px')
            if edge == 'right':
                self.assertEqual(menu['x'] + menu['width'], self.js('return innerWidth'))
                self.assertEqual(self.js('return getComputedStyle(document.body).paddingLeft'), '0px')
            else:
                self.assertEqual(menu['x'], 0)
                self.assertEqual(self.js('return getComputedStyle(document.body).paddingRight'), '0px')
            self.assertEqual(self.node('#nav-pin-' + edge).get_attribute('aria-pressed'), 'true')
        # Pressing the selected edge returns to a closed overlay menu.
        self.node('#nav-pin-left').click()
        self.assertEqual(self.js('return document.documentElement.dataset.navMode'), 'overlay')
        self.assertFalse(self.node('#nav-menu').is_displayed())
        self.assertTrue(self.node('#nav-toggle').is_displayed())
        self.node('#nav-toggle').click()
        self.node('#nav-pin-right').click()
        self.assertFalse(self.js('return document.querySelector("#nav-menu").matches(":modal")'))
        self.assertEqual(self.js('return document.documentElement.dataset.navMode'), 'right')

    def test_preferences_applied_in_head_and_migrated(self):
        for saved, expected in (('burger', 'overlay'), ('sidebar', 'left'), ('right', 'right')):
            self.js('localStorage.rbNavigation = JSON.stringify({mode:"' + saved + '",size:"icons"})')
            self.browser.get(self.url + '/head-only')
            self.assertEqual(self.js('return document.documentElement.dataset.navMode'), expected)
            self.assertEqual(self.js('return document.documentElement.dataset.navSize'), 'icons')
            self.assertEqual(self.js('return getComputedStyle(document.body).paddingRight'),
                             '64px' if expected == 'right' else '0px')
        self.js('localStorage.rbNavigation = "invalid JSON"')
        self.browser.refresh()
        self.assertEqual(self.js('return document.documentElement.dataset.navMode'), 'left')

    def test_waiting_agents_have_separate_queue(self):
        self.js("""WORK={work:[]};PENDING=[];AGENTS=[
            {id:'queued',description:'Waiting task',waiting:true,limit:4,queued:new Date().toISOString()},
            {id:'active',description:'Active task',started:new Date().toISOString()}
        ];renderWork()""")
        self.assertEqual([n.text for n in self.browser.find_elements(By.CSS_SELECTOR, '#work h1')],
                         ['В очереди · 1', 'В работе, ещё не в girar · 1'])
        tables = self.browser.find_elements(By.CSS_SELECTOR, '#work table')
        self.assertIn('Active task', tables[1].text)
        self.assertNotIn('Waiting task', tables[1].text)
        self.assertIn('Waiting task', tables[0].text)
        self.assertIn('В очереди', tables[0].text)
        self.js('AGENTS=AGENTS.filter(a=>a.waiting);renderWork()')
        self.assertNotIn('В работе', self.node('#work').text)

    def test_burger_keyboard_and_saved_mode(self):
        self.configure('overlay')
        self.browser.refresh()
        self.assertTrue(self.node('#nav-toggle').is_displayed())
        self.assertFalse(self.node('#nav-menu').is_displayed())
        self.assertEqual(self.js('return getComputedStyle(document.body).paddingLeft'), '0px')
        self.node('#nav-toggle').click()
        self.assertTrue(self.js('return document.querySelector("#nav-menu").matches(":modal")'))
        self.assertTrue(self.js('const m=document.querySelector("#nav-menu").getBoundingClientRect(),t=document.querySelector(".topbar").getBoundingClientRect();return Math.abs(m.top-t.bottom)<1 && Math.abs(m.bottom-innerHeight)<1'))
        self.assertEqual(self.node('#nav-toggle').get_attribute('aria-expanded'), 'true')
        # At the boundary Chromium may give one Tab to browser chrome, then wrap.
        self.node('#nav-pin-right').send_keys(Keys.TAB, Keys.TAB)
        self.assertTrue(self.js('return document.querySelector("#nav-menu").contains(document.activeElement)'))
        self.browser.switch_to.active_element.send_keys(Keys.ESCAPE)
        self.wait.until(lambda b: not self.node('#nav-menu').is_displayed()
                        and self.node('#nav-toggle').get_attribute('aria-expanded') == 'false')
        self.assertEqual(self.js('return document.activeElement.id'), 'nav-toggle')
        self.assertEqual(self.node('#nav-toggle').get_attribute('aria-expanded'), 'false')
        self.configure('left', 'icons')
        self.assertFalse(self.node('.tab .nav-label').is_displayed())

    def test_mobile_preserves_desktop_preference(self):
        self.configure('right', 'icons')
        self.browser.execute_cdp_cmd('Emulation.setDeviceMetricsOverride',
                                     dict(width=768, height=844, deviceScaleFactor=1, mobile=True))
        self.wait.until(lambda b: self.node('#nav-toggle').is_displayed())
        self.assertFalse(self.node('#nav-menu').is_displayed())
        self.node('#nav-toggle').click()
        self.assertTrue(self.node('.tab .nav-label').is_displayed())
        self.assertEqual(self.node('#nav-collapse').text, '')
        self.assertEqual(self.node('#nav-collapse').accessible_name, 'Закрыть меню')
        self.assertEqual(self.node('#nav-collapse').get_attribute('title'), 'Закрыть меню')
        self.assertFalse(self.node('#nav-pin-left').is_enabled())
        self.assertFalse(self.node('#nav-pin-right').is_enabled())
        self.assertEqual(self.js('return getComputedStyle(document.body).paddingRight'), '0px')
        self.assertTrue(self.js('return document.documentElement.scrollWidth <= innerWidth'))
        self.node('.tab[href="/bugs"]').click()
        self.wait.until(lambda b: 'sample-package' in self.node('#blist').text)
        self.assertFalse(self.node('#nav-menu').is_displayed())
        self.browser.execute_cdp_cmd('Emulation.clearDeviceMetricsOverride', {})
        self.wait.until(lambda b: self.node('#nav-menu').is_displayed())
        self.assertFalse(self.node('.tab .nav-label').is_displayed())
        self.assertEqual(json.loads(self.js('return localStorage.rbNavigation')),
                         {'mode': 'right', 'size': 'icons'})

    def test_build_reload_only_blocked_by_modal(self):
        self.wait.until(lambda b: b.execute_script('return BUILD0 === "fixture"'))
        before = FixtureHandler.visits['/']
        self.node('#nav-preferences').click()
        self.js('staleBuild("new-build")')
        self.assertIn('Packboat обновлён', self.node('#upd').text)
        self.assertEqual(FixtureHandler.visits['/'], before)
        self.node('#nav-settings button').click()
        self.js('staleBuild("new-build")')
        self.wait.until(lambda b: FixtureHandler.visits['/'] > before)


if __name__ == '__main__':
    unittest.main()
