"""Offline tests: no internet or API key needed.  Run:  python -m unittest -v"""

import csv
import json
import os
import tempfile
import sqlite3
import time
import unittest
import unittest.mock

from hunter.agent import import_results, write_todo
from hunter.countries import apply_location, find_country, remote_setting
from hunter.models import Company
from hunter.output import HEADERS, SHEET_HEADERS, sheet_rows, write_csv, write_google_sheet
from hunter.pipeline import Pipeline, best_email
from hunter.store import Store
from hunter.web import (Http, extract_emails, find_links, html_to_text, is_blocked,
                        never_fetch, normalize_domain)

CONFIG = {
    "location_keywords": ["Dresden", "Sachsen"],
    "search_queries": ["startup dresden"],
    "max_search_results_per_query": 5,
    "seed_pages": [],
    "use_job_board": True,
    "job_board_pages": 2,
    "max_pages_to_read_per_run": 10,
    "max_new_companies_per_run": 10,
    "min_fit_score": 6,
    "email_language": "English",
}

PAGES = {
    "https://news.example/dresden-startups": "<html><body><h1>5 startups from Dresden</h1>"
        "<p>Robocrop builds farm robots.</p><p>Muenchen GmbH is in Munich.</p></body></html>",
    "https://robocrop.io": '<html><body><p>Robocrop - AI for farms, Dresden.</p>'
        '<a href="/impressum">Impressum</a><a href="https://twitter.com/x">Twitter</a></body></html>',
    "https://robocrop.io/impressum": "<p>Robocrop GmbH, 01069 Dresden. "
        "datenschutz@robocrop.io, hello@robocrop.io, logo@2x.png</p>",
    "https://munichtech.de": "<p>Munichtech, based in Munich, Bavaria.</p>",
    "https://quantdresden.de": "<p>Quant Dresden UG builds trading software in Dresden. "
        "jobs@quantdresden.de</p>",
}


class FakeHttp:
    def __init__(self):
        self.requested = []

    def get(self, url):
        self.requested.append(url)
        return PAGES.get(url)

    def get_json(self, url):
        if url.endswith("page=1"):
            return {"data": [
                {"company_name": "Quant Dresden UG", "title": "Backend Developer",
                 "location": "Dresden", "url": "https://jobs.example/1"},
                {"company_name": "Berlin Corp", "title": "Dev", "location": "Berlin",
                 "url": "https://jobs.example/2"},
            ]}
        return {"data": []}


def fake_search(query, max_results):
    results = {
        "startup dresden": [{"href": "https://news.example/dresden-startups"}],
        "Quant Dresden UG Dresden": [
            {"href": "https://www.linkedin.com/company/quant"},  # blocked, skipped
            {"href": "https://quantdresden.de/"},
        ],
        "Munichtech Dresden": [{"href": "https://munichtech.de"}],
    }
    return results.get(query, [])


class FakeLLM:
    def __init__(self):
        self.drafts = 0

    def extract_startups(self, text, url, region, *where):
        return [
            {"name": "Robocrop", "website": "https://robocrop.io", "note": "farm robots"},
            {"name": "Munichtech", "website": "", "note": "?"},
        ]

    def qualify(self, name, website, text, emails, region, profile, *where):
        good = name == "Robocrop"
        return {
            "is_young_startup": True, "in_region": True, "builds_software": True,
            "what_they_build": f"{name} product", "stage": "seed", "team_size": "2-5",
            "tech_stack": ["Python"], "founders": [], "fit_score": 8 if good else 4,
            "contact_email": "hello@robocrop.io" if good else "", "fit_reason": "test",
        }

    def draft_email(self, summary, profile, language):
        self.drafts += 1
        return {"subject": "Hello", "body": "Hi there"}


class WebHelpers(unittest.TestCase):
    def test_normalize_domain(self):
        self.assertEqual(normalize_domain("https://www.Robocrop.io/about?x=1"), "robocrop.io")
        self.assertEqual(normalize_domain("robocrop.io"), "robocrop.io")
        self.assertEqual(normalize_domain(""), "")
        self.assertEqual(normalize_domain("not a url"), "")

    def test_is_blocked_includes_subdomains(self):
        self.assertTrue(is_blocked("de.linkedin.com"))
        self.assertTrue(is_blocked("tu-dresden.de"))
        self.assertFalse(is_blocked("robocrop.io"))

    def test_extract_emails(self):
        text = "Mail: info [at] startup.de, Team@Startup.de, team@startup.de, icon@2x.png"
        self.assertEqual(extract_emails(text), ["info@startup.de", "team@startup.de"])

    def test_find_links_and_text(self):
        html = PAGES["https://robocrop.io"]
        self.assertEqual(find_links(html, "https://robocrop.io", ["impressum"]),
                         ["https://robocrop.io/impressum"])
        self.assertIn("AI for farms", html_to_text(html))

    def test_best_email_skips_privacy_addresses(self):
        self.assertEqual(best_email(["datenschutz@a.de", "hi@a.de"]), "hi@a.de")
        self.assertEqual(best_email(["privacy@a.de"]), "")


class StoreTests(unittest.TestCase):
    def test_add_seen_reject_and_export(self):
        store = Store(":memory:")
        store.add(Company(name="A", domain="a.de", website="https://a.de", fit_score=3,
                          tech_stack=["Go"]))
        store.add(Company(name="B", domain="b.de", website="https://b.de", fit_score=9))
        store.reject("c.de", "not a startup")
        self.assertTrue(store.seen("a.de"))
        self.assertTrue(store.seen("c.de"))
        self.assertFalse(store.seen("d.de"))
        pending = store.not_exported()
        self.assertEqual([c.name for c in pending], ["B", "A"])  # best fit first
        self.assertEqual(pending[1].tech_stack, ["Go"])
        store.mark_exported(["a.de", "b.de"])
        self.assertEqual(store.not_exported(), [])
        self.assertEqual(store.count(), 2)


class PipelineTests(unittest.TestCase):
    def make(self, llm):
        return Pipeline(CONFIG, Store(":memory:"), FakeHttp(), fake_search, llm=llm,
                        profile="me", log=lambda *a: None)

    def test_full_run_with_ai(self):
        llm = FakeLLM()
        pipeline = self.make(llm)
        new = pipeline.run()
        names = sorted(c.name for c in new)
        self.assertEqual(names, ["Quant Dresden UG", "Robocrop"])  # Munich rejected
        robo = next(c for c in new if c.name == "Robocrop")
        self.assertEqual(robo.contact_email, "hello@robocrop.io")
        self.assertEqual(robo.email_subject, "Hello")
        quant = next(c for c in new if c.name == "Quant Dresden UG")
        self.assertEqual(quant.website, "https://quantdresden.de")
        self.assertEqual(quant.hint, "Hiring: Backend Developer")
        self.assertEqual(quant.contact_email, "jobs@quantdresden.de")  # fallback email
        self.assertEqual(quant.email_body, "")  # fit 4 < 6, so no draft
        self.assertEqual(llm.drafts, 1)
        self.assertTrue(pipeline.store.seen("munichtech.de"))  # remembered as rejected

        # A second run finds nothing new and never re-reads rejected sites.
        pipeline.http.requested.clear()
        self.assertEqual(pipeline.run(), [])
        self.assertNotIn("https://munichtech.de", pipeline.http.requested)

    def test_run_without_ai_uses_job_board_only(self):
        new = self.make(None).run()
        self.assertEqual([c.name for c in new], ["Quant Dresden UG"])
        self.assertEqual(new[0].fit_score, 0)

    def test_respects_max_new_companies(self):
        pipeline = self.make(FakeLLM())
        pipeline.cfg = dict(CONFIG, max_new_companies_per_run=1)
        self.assertEqual(len(pipeline.run()), 1)


def assessment(**changes):
    a = {"is_young_startup": True, "in_region": True, "builds_software": True,
         "what_they_build": "x", "stage": "seed", "team_size": "2-5", "tech_stack": [],
         "founders": [], "contact_email": "", "fit_score": 8, "fit_reason": "test"}
    return dict(a, **changes)


class LocationTests(unittest.TestCase):
    def test_city_and_country_become_search_settings(self):
        cfg = {"country": "nl", "city": "Utrecht", "nearby": ["Zeist"],
               "extra_search_queries": ["{city} fintech"], "use_job_board": True}
        notes = apply_location(cfg)
        self.assertEqual(cfg["country"], "Netherlands")
        self.assertEqual(cfg["location_keywords"], ["Utrecht", "Zeist"])  # not the country
        self.assertEqual(cfg["region"], "Utrecht, Netherlands")
        self.assertEqual(cfg["search_region"], "nl-nl")
        self.assertIn("startups in Utrecht lijst", cfg["search_queries"])  # local language
        self.assertIn("Utrecht startups list", cfg["search_queries"])      # English
        self.assertIn("Utrecht fintech", cfg["search_queries"])            # user's own
        self.assertFalse(cfg["use_job_board"])  # the job board only covers Germany
        self.assertEqual(len(notes), 1)

    def test_germany_keeps_job_board(self):
        cfg = {"country": "Deutschland", "city": "Leipzig", "use_job_board": True}
        self.assertEqual(apply_location(cfg), [])
        self.assertTrue(cfg["use_job_board"])

    def test_unknown_country_and_old_configs(self):
        self.assertIsNone(find_country("Narnia"))
        with self.assertRaises(ValueError):
            apply_location({"country": "Narnia", "city": "X"})
        old = dict(CONFIG)
        apply_location(old)  # no city: old-style settings are left alone
        self.assertEqual(old["location_keywords"], CONFIG["location_keywords"])


class SearchAreaTests(unittest.TestCase):
    def test_whole_state(self):
        cfg = {"country": "Germany", "search_area": "state", "state": "Sachsen",
               "city": "Dresden", "nearby": ["Saxony", "Leipzig"]}
        apply_location(cfg)
        self.assertEqual(cfg["location_keywords"], ["Sachsen", "Dresden", "Saxony", "Leipzig"])
        self.assertEqual(cfg["region"], "Sachsen, Germany")
        self.assertIn("Startups in Sachsen Liste", cfg["search_queries"])
        self.assertNotIn("Germany", cfg["location_keywords"])  # not the whole country

    def test_whole_country(self):
        cfg = {"country": "de", "search_area": "country", "city": "Dresden"}
        apply_location(cfg)
        self.assertEqual(cfg["region"], "Germany")
        self.assertEqual(cfg["location_keywords"], ["Germany", "Deutschland"])  # never "de"
        self.assertIn("Startups in Deutschland Liste", cfg["search_queries"])  # local name
        self.assertIn("Germany startups list", cfg["search_queries"])          # English name

    def test_invalid_area_settings(self):
        with self.assertRaises(ValueError):
            apply_location({"country": "Germany", "search_area": "state"})  # no state
        with self.assertRaises(ValueError):
            apply_location({"country": "Germany", "search_area": "planet", "city": "X"})
        with self.assertRaises(ValueError):
            apply_location({"country": "Germany"})  # city area needs a city

    def test_remote_setting(self):
        self.assertEqual(remote_setting(None), "no")
        self.assertEqual(remote_setting(False), "no")   # YAML reads false/no as False
        self.assertEqual(remote_setting(True), "also")
        self.assertEqual(remote_setting("only"), "only")
        with self.assertRaises(ValueError):
            remote_setting("sometimes")
        cfg = {"country": "Germany", "city": "Dresden", "remote": True}
        notes = apply_location(cfg)
        self.assertEqual(cfg["remote"], "also")
        self.assertIn("remote-first startup Germany", cfg["search_queries"])
        self.assertEqual(len(notes), 1)
        plain = {"country": "Germany", "city": "Dresden"}
        apply_location(plain)
        self.assertEqual(plain["remote"], "no")
        self.assertFalse(any("remote" in q for q in plain["search_queries"]))


class RemoteTests(unittest.TestCase):
    def make(self, remote, area="city"):
        cfg = dict(CONFIG, remote=remote, search_area=area, country="Germany",
                   country_keywords=["Germany", "Deutschland"])
        return Pipeline(cfg, Store(":memory:"), FakeHttp(), fake_search, log=lambda *a: None)

    def test_job_board_filter(self):
        dresden = {"location": "Dresden", "remote": False}
        berlin_remote = {"location": "Berlin", "remote": True}
        berlin = {"location": "Berlin", "remote": False}
        no, also, only = self.make("no"), self.make("also"), self.make("only")
        self.assertEqual([no.job_matches(j) for j in (dresden, berlin_remote, berlin)],
                         [True, False, False])
        self.assertEqual([also.job_matches(j) for j in (dresden, berlin_remote, berlin)],
                         [True, True, False])
        self.assertEqual([only.job_matches(j) for j in (dresden, berlin_remote, berlin)],
                         [False, True, False])
        self.assertTrue(self.make("no", area="country").job_matches(berlin))

    def test_remote_companies_elsewhere_in_the_country(self):
        def check(remote, **a):
            pipeline = self.make(remote)
            c = Company(name="A", domain="a.de", website="https://a.de")
            return pipeline.apply_assessment(c, assessment(**a)), c
        elsewhere = dict(in_region=False, offers_remote=True)
        self.assertFalse(check("no", **elsewhere)[0])
        kept, company = check("also", **elsewhere)
        self.assertTrue(kept)
        self.assertEqual(company.remote, "yes")
        self.assertFalse(check("also", in_region=False, offers_remote=False)[0])
        self.assertFalse(check("only", in_region=True, offers_remote=False)[0])
        self.assertTrue(check("only", **elsewhere)[0])
        kept, company = check("no")  # in the area, nothing said about remote
        self.assertTrue(kept)
        self.assertEqual(company.remote, "not stated")

    def test_website_only_needs_the_country_when_remote_is_wanted(self):
        self.assertNotIn("germany", self.make("no").keywords)
        self.assertIn("germany", self.make("also").keywords)


class UpgradeTests(unittest.TestCase):
    def test_old_database_gets_new_columns(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "old.db")
            db = sqlite3.connect(path)
            db.execute("CREATE TABLE companies (domain TEXT PRIMARY KEY, name TEXT, "
                       "website TEXT, exported INTEGER DEFAULT 0)")
            db.commit()
            db.close()
            store = Store(path)
            store.add(Company(name="A", domain="a.de", website="w", remote="yes"))
            self.assertEqual(store.get("a.de").remote, "yes")
            store.db.close()

    def test_old_csv_keeps_its_columns(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "s.csv")
            old_header = [h for h in HEADERS if h != "Remote"]
            with open(path, "w", newline="", encoding="utf-8") as f:
                csv.writer(f).writerow(old_header)
            write_csv(path, [Company(name="A", domain="a.de", website="https://a.de",
                                     remote="yes")])
            with open(path, encoding="utf-8") as f:
                rows = list(csv.reader(f))
            self.assertEqual(rows[1][old_header.index("Website")], "https://a.de")
            self.assertNotIn("yes", rows[1])

    def test_old_sheet_without_remote_column_is_fine(self):
        header = [h for h in SHEET_HEADERS if h != "Remote"]
        rows, missing = sheet_rows(header, [Company(name="A", domain="a.de", website="w")])
        self.assertEqual(missing, [])


class FakeResponse:
    def __init__(self, status=200, text="", content_type="text/html"):
        self.status_code, self.text = status, text
        self.ok = 200 <= status < 300
        self.headers = {"Content-Type": content_type}


class FakeSession:
    """Stands in for requests.Session: answers from a dict, records every URL."""

    def __init__(self, responses):
        self.responses, self.requested, self.headers = responses, [], {}

    def get(self, url, timeout):
        self.requested.append(url)
        return self.responses.get(url, FakeResponse(404))


class PoliteHttpTests(unittest.TestCase):
    def make(self, responses):
        http = Http(delay_seconds=0, site_delay_seconds=0, log=lambda *a: None)
        http.session = FakeSession(responses)
        return http

    def test_never_fetches_social_networks(self):
        for domain in ["linkedin.com", "de.linkedin.com", "x.com", "indeed.fr", "glassdoor.co.uk"]:
            self.assertTrue(never_fetch(domain), domain)
        self.assertFalse(never_fetch("robocrop.io"))
        http = self.make({})
        self.assertIsNone(http.get("https://www.linkedin.com/company/robocrop"))
        self.assertEqual(http.session.requested, [])  # not even robots.txt

    def test_obeys_robots_txt(self):
        http = self.make({
            "https://a.de/robots.txt": FakeResponse(text="User-agent: *\nDisallow: /private"),
            "https://a.de/": FakeResponse(text="<p>home</p>"),
        })
        self.assertEqual(http.get("https://a.de/"), "<p>home</p>")
        self.assertIsNone(http.get("https://a.de/private/team"))
        self.assertNotIn("https://a.de/private/team", http.session.requested)

    def test_missing_robots_allows_but_server_error_blocks(self):
        http = self.make({"https://a.de/": FakeResponse(text="ok"),  # robots.txt is 404
                          "https://b.de/robots.txt": FakeResponse(500)})
        self.assertEqual(http.get("https://a.de/"), "ok")
        self.assertIsNone(http.get("https://b.de/"))
        self.assertNotIn("https://b.de/", http.session.requested)

    def test_uses_crawl_delay(self):
        http = self.make({"https://a.de/robots.txt":
                          FakeResponse(text="User-agent: *\nCrawl-delay: 4")})
        http.allowed("https://a.de/")
        self.assertEqual(http._site_delay["https://a.de"], 4.0)

    def test_waits_longer_between_pages_of_the_same_site(self):
        http = self.make({})
        http.delay, http.site_delay = 0, 5
        http._site_last["https://a.de"] = time.time()
        slept = []
        with unittest.mock.patch("hunter.web.time.sleep", slept.append):
            http._wait("https://b.de")   # another site: no pause
            http._wait("https://a.de")   # same site again: about 5 seconds
        self.assertEqual(len(slept), 1)
        self.assertGreater(slept[0], 4)

    def test_backs_off_after_too_many_requests(self):
        http = self.make({"https://a.de/robots.txt": FakeResponse(text=""),
                          "https://a.de/1": FakeResponse(429)})
        self.assertIsNone(http.get("https://a.de/1"))
        self.assertIsNone(http.get("https://a.de/2"))
        self.assertNotIn("https://a.de/2", http.session.requested)


class AssessmentGuardTests(unittest.TestCase):
    def test_drops_invented_email(self):
        pipeline = Pipeline(CONFIG, Store(":memory:"), FakeHttp(), fake_search)
        c = Company(name="A", domain="a.de", website="https://a.de",
                    emails_on_site=["hi@a.de"], contact_email="hi@a.de")
        self.assertTrue(pipeline.apply_assessment(c, assessment(contact_email="ceo@a.de")))
        self.assertEqual(c.contact_email, "hi@a.de")  # kept the one actually on the site


class AgentModeTests(unittest.TestCase):
    """No API key: the pipeline collects, a coding assistant reviews, we import."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.pipeline = Pipeline(CONFIG, Store(":memory:"), FakeHttp(), fake_search,
                                 log=lambda *a: None, agent_mode=True)

    def tearDown(self):
        self.tmp.cleanup()

    def collect(self):
        self.pipeline.run()
        return write_todo(self.tmp.name, self.pipeline, CONFIG)

    def review(self, companies):
        with open(os.path.join(self.tmp.name, "results.json"), "w") as f:
            json.dump({"companies": companies}, f)
        return import_results(self.tmp.name, self.pipeline, CONFIG, log=lambda *a: None)

    def test_collect_holds_companies_for_review(self):
        todo = self.collect()
        self.assertEqual([c["domain"] for c in todo["companies"]], ["quantdresden.de"])
        self.assertIn("trading software", todo["companies"][0]["website_text"])
        self.assertEqual(todo["pages_to_read"], ["https://news.example/dresden-startups"])
        self.assertIn("quantdresden.de", todo["instructions"]["already_known_domains"])
        self.assertEqual(self.pipeline.store.not_exported(), [])  # not in the sheet yet

    def test_import_saves_checked_results(self):
        self.collect()
        saved = self.review([
            # From todo.json, with an invented email that must be dropped.
            dict(assessment(contact_email="ceo@invented.de"), website="https://quantdresden.de",
                 name="Quant Dresden UG", email_subject="Hi", email_body="Draft"),
            # Found by the assistant on a page: the site is checked like any lead.
            dict(assessment(contact_email="hello@robocrop.io", fit_score=7),
                 website="https://robocrop.io", name="Robocrop", note="news page",
                 email_subject="Hello", email_body="Draft 2"),
            # Not in the region, so the import rejects it.
            dict(assessment(), website="https://munichtech.de", name="Munichtech"),
            {"website": "https://broken.de", "name": "Broken"},  # missing fields
        ])
        by_name = {c.name: c for c in saved}
        self.assertEqual(sorted(by_name), ["Quant Dresden UG", "Robocrop"])
        self.assertEqual(by_name["Quant Dresden UG"].contact_email, "jobs@quantdresden.de")
        self.assertEqual(by_name["Robocrop"].email_body, "Draft 2")
        self.assertEqual(by_name["Robocrop"].source, "coding assistant")
        self.assertEqual(len(self.pipeline.store.not_exported()), 2)
        self.assertTrue(self.pipeline.store.seen("munichtech.de"))
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "results.json")))
        with open(os.path.join(self.tmp.name, "todo.json")) as f:
            self.assertEqual(json.load(f)["companies"], [])

    def test_import_rejects_and_keeps_unreviewed(self):
        self.collect()
        saved = self.review([dict(assessment(is_young_startup=False),
                                  website="https://quantdresden.de", name="Quant")])
        self.assertEqual(saved, [])
        self.assertIsNone(self.pipeline.store.get("quantdresden.de"))  # removed
        self.assertTrue(self.pipeline.store.seen("quantdresden.de"))   # and remembered


class OutputTests(unittest.TestCase):
    def test_csv_appends_with_one_header(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "out", "s.csv")
            c = Company(name="A", domain="a.de", website="https://a.de", fit_score=7,
                        email_body="Hi,\nline two")
            write_csv(path, [c])
            write_csv(path, [c])
            with open(path, encoding="utf-8") as f:
                rows = list(csv.reader(f))
            self.assertEqual(rows[0], HEADERS)
            self.assertEqual(len(rows), 3)
            self.assertEqual(rows[1][HEADERS.index("Email draft")], "Hi,\nline two")

    def test_sheet_skipped_without_credentials(self):
        self.assertIsNone(write_google_sheet("/nonexistent.json", "x", []))

    def test_sheet_rows_follow_the_sheets_own_columns(self):
        # The user moved "Company" first and added their own columns in between
        # and at the end.
        header = (["Company", "My notes"] + [h for h in SHEET_HEADERS if h != "Company"]
                  + ["Interview date"])
        c = Company(name="A", domain="a.de", website="https://a.de", fit_score=7)
        rows, missing = sheet_rows(header, [c])
        self.assertEqual(missing, [])
        row = rows[0]
        self.assertEqual(row[0], "A")
        self.assertEqual(row[1], "")  # the user's own column stays empty
        self.assertEqual(row[header.index("Website")], "https://a.de")
        self.assertEqual(row[header.index("Email sent")], "Not sent")
        self.assertEqual(row[header.index("LinkedIn message")], "Not sent")
        self.assertEqual(len(row), len(header) - 1)  # never reaches "Interview date"

    def test_new_sheet_gets_tracking_columns(self):
        self.assertEqual(SHEET_HEADERS[-2:], ["Email sent", "LinkedIn message"])
        rows, missing = sheet_rows(SHEET_HEADERS, [Company(name="A", domain="a.de", website="w")])
        self.assertEqual(rows[0][-2:], ["Not sent", "Not sent"])
        self.assertEqual(missing, [])

    def test_sheet_rows_skip_missing_columns(self):
        header = ["Company", "Website"]
        rows, missing = sheet_rows(header, [Company(name="A", domain="a.de", website="w")])
        self.assertEqual(rows, [["A", "w"]])
        self.assertIn("Email draft", missing)
        self.assertNotIn("Email sent", missing)  # tracking columns are optional


if __name__ == "__main__":
    unittest.main()
