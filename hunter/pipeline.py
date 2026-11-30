"""The main flow: collect leads -> find websites -> read them -> score -> draft emails."""

from __future__ import annotations

import datetime as dt

from .llm import describe
from .models import Company, Lead
from .store import REVIEW_STATUS
from .web import (SEARCH_ENGINE_DOMAINS, extract_emails, find_links, html_to_text, is_blocked, never_fetch,
                  normalize_domain)

JOB_BOARD_URL = "https://www.arbeitnow.com/api/job-board-api?page={page}"
# Pages worth reading besides the homepage, most useful first: legal notices and
# contact pages (where companies publish an email), then about/team pages.
# Covers the languages of the supported countries (see hunter/countries.py).
EXTRA_PAGE_WORDS = [
    "impressum", "imprint", "legal notice", "mentions légales", "mentions-legales",
    "aviso legal", "aviso-legal", "note legali", "colofon",
    "kontakt", "contact", "contacto", "contatti", "contato", "yhteystiedot", "kontakty",
    "about", "über uns", "à propos", "a-propos", "sobre nosotros", "chi siamo",
    "over ons", "om oss", "om os", "o nas", "meistä", "team", "équipe", "equipo",
]
LEGAL_EMAIL_WORDS = ("datenschutz", "privacy", "privacidad", "privacite", "dsgvo", "gdpr",
                     "rgpd", "avg", "legal", "noreply", "no-reply", "donotreply")


def best_email(emails: list[str]) -> str:
    """First email that isn't a legal/privacy/no-reply address."""
    for email in emails:
        if not email.startswith(LEGAL_EMAIL_WORDS):
            return email
    return ""


class Pipeline:
    def __init__(self, config, store, http, search, llm=None, profile="", log=print,
                 agent_mode=False):
        self.cfg = config
        self.store = store
        self.http = http          # fetches pages (hunter.web.Http)
        self.search = search      # function(query, max_results) -> results
        self.llm = llm            # hunter.llm.LLM, or None to skip the AI steps
        self.profile = profile
        self.log = log
        self.region = config.get("region") or ", ".join(config["location_keywords"][:3])
        self.country = config.get("country", "")
        # remote: "no" (only the search area), "also" (plus remote-friendly
        # startups anywhere in the country) or "only" (remote-friendly ones only).
        self.remote = config.get("remote", "no")
        self.area = config.get("search_area", "city")
        area_words = [k.lower() for k in config["location_keywords"]]
        # A remote-friendly company may be anywhere in the country, so its website
        # only has to mention the country. Whether it really offers remote work is
        # judged when it's scored.
        country_words = [k.lower() for k in config.get("country_keywords") or []]
        self.keywords = area_words + (country_words if self.remote != "no" else [])
        # Agent mode: no API key. Companies are collected and read for free, then
        # left for a coding assistant to score (see hunter/agent.py).
        self.agent_mode = agent_mode
        self.to_review = []        # (company, website text) pairs
        self.pages_for_agent = []  # article URLs the assistant can mine for startups

    # ------------------------------------------------------------ step 1: leads
    def job_matches(self, job: dict) -> bool:
        """Is this job board ad in the search area, or remote when that's wanted?"""
        remote = bool(job.get("remote"))
        if self.remote == "only":
            return remote
        if self.area == "country":  # the job board only lists jobs in Germany
            return True
        location = (job.get("location") or "").lower()
        in_area = any(k.lower() in location for k in self.cfg["location_keywords"])
        return in_area or (remote and self.remote == "also")

    def leads_from_job_board(self) -> list[Lead]:
        leads = []
        for page in range(1, self.cfg.get("job_board_pages", 3) + 1):
            data = self.http.get_json(JOB_BOARD_URL.format(page=page))
            if data is None and page == 1:
                self.log("  ! job board could not be reached (check your internet)")
            if not data or not data.get("data"):
                break
            for job in data["data"]:
                if self.job_matches(job):
                    leads.append(Lead(
                        name=job.get("company_name", "").strip(),
                        source="job board",
                        source_url=job.get("url", ""),
                        hint=f"Hiring: {job.get('title', '')}"
                             + (" (remote)" if job.get("remote") else ""),
                    ))
        self.log(f"  job board: {len(leads)} jobs in the region")
        return leads

    def pages_to_read(self) -> list[str]:
        urls = list(self.cfg.get("seed_pages") or [])
        for query in self.cfg["search_queries"]:
            for result in self.search(query, self.cfg["max_search_results_per_query"]):
                url = result.get("href", "")
                domain = normalize_domain(url)
                if (url.startswith("http") and url not in urls and not never_fetch(domain)
                        and domain not in SEARCH_ENGINE_DOMAINS):
                    urls.append(url)
        return urls[: self.cfg["max_pages_to_read_per_run"]]

    def leads_from_pages(self) -> list[Lead]:
        if self.agent_mode:
            self.pages_for_agent = self.pages_to_read()
            self.log(f"  web pages: {len(self.pages_for_agent)} found, "
                     "left for your coding assistant to read")
            return []
        if not self.llm:
            self.log("  web pages: skipped (needs an AI API key or agent mode to read them)")
            return []
        leads = []
        pages = self.pages_to_read()
        self.log(f"  reading {len(pages)} web pages...")
        for url in pages:
            html = self.http.get(url)
            if not html:
                continue
            try:
                found = self.llm.extract_startups(html_to_text(html), url, self.region,
                                                  self.remote, self.country)
            except Exception as error:
                self.log(f"  ! could not read {url}: {error}")
                continue
            for s in found:
                leads.append(Lead(name=s["name"].strip(), website=s.get("website", ""),
                                  source="web", source_url=url, hint=s.get("note", "")))
        self.log(f"  web pages: {len(leads)} startup mentions")
        return leads

    # ------------------------------------------------------- step 2: websites
    def find_website(self, lead: Lead) -> str:
        if lead.website and not is_blocked(normalize_domain(lead.website)):
            return lead.website
        for result in self.search(f"{lead.name} {self.cfg['location_keywords'][0]}", 5):
            domain = normalize_domain(result.get("href", ""))
            if domain and not is_blocked(domain):
                return f"https://{domain}"
        return ""

    # --------------------------------------------------- step 3: read the site
    def read_site(self, website: str) -> tuple[str, list[str]]:
        html = self.http.get(website)
        if not html:
            return "", []
        texts = [html_to_text(html, 4000)]
        emails = extract_emails(html)
        for link in find_links(html, website, EXTRA_PAGE_WORDS)[:3]:
            if normalize_domain(link) != normalize_domain(website):
                continue
            sub = self.http.get(link)
            if sub:
                texts.append(html_to_text(sub, 2500))
                emails += [e for e in extract_emails(sub) if e not in emails]
        return "\n\n".join(texts), emails

    def examine(self, lead: Lead) -> tuple[Company, str] | None:
        """Find and read a lead's website. None if it's known, unreachable or out of region."""
        website = self.find_website(lead)
        domain = normalize_domain(website)
        if not domain or is_blocked(domain) or self.store.seen(domain):
            return None
        text, emails = self.read_site(website)
        if not text:
            self.store.reject(domain, "website unreachable")
            return None
        if not any(k in (text + lead.hint).lower() for k in self.keywords):
            self.store.reject(domain, "no sign of the region on the site")
            return None
        company = Company(
            name=lead.name, domain=domain, website=website, source=lead.source,
            source_url=lead.source_url, hint=lead.hint,
            found_on=dt.date.today().isoformat(), emails_on_site=emails,
            contact_email=best_email(emails),
        )
        return company, text

    # ------------------------------------------------------------- the run
    def run(self) -> list[Company]:
        self.log("1/4 Collecting leads")
        leads = []
        if self.cfg.get("use_job_board"):
            leads += self.leads_from_job_board()
        leads += self.leads_from_pages()

        self.log("2/4 Checking companies")
        new, seen_names, checked = [], set(), 0
        # A whole country (or remote jobs) can mean hundreds of leads; each one
        # costs a search and a few slow page visits, so stop after a limit.
        max_checks = self.cfg.get("max_leads_to_check_per_run", 100)
        for lead in leads:
            if len(new) >= self.cfg["max_new_companies_per_run"]:
                self.log("  reached max_new_companies_per_run, stopping")
                break
            if checked >= max_checks:
                self.log("  reached max_leads_to_check_per_run, the rest wait for next time")
                break
            key = lead.name.lower()
            if not lead.name or key in seen_names:
                continue
            seen_names.add(key)
            if self.store.seen(normalize_domain(lead.website)):
                continue  # known already, costs nothing to skip
            checked += 1

            found = self.examine(lead)
            if not found:
                continue
            company, text = found
            if self.agent_mode:
                company.status = REVIEW_STATUS
                self.to_review.append((company, text))
            elif self.llm and not self.score(company, text):
                continue
            self.store.add(company)
            new.append(company)
            if self.agent_mode:
                self.log(f"  + {company.name} ({company.domain}) waiting for review")
            else:
                self.log(f"  + {company.name} ({company.domain}) fit {company.fit_score}/10")

        self.log("3/4 Drafting emails")
        drafted = 0
        if self.llm:
            for company in new:
                if company.fit_score >= self.cfg["min_fit_score"] and company.contact_email:
                    try:
                        draft = self.llm.draft_email(
                            describe(company), self.profile, self.cfg["email_language"])
                        company.email_subject = draft["subject"]
                        company.email_body = draft["body"]
                        self.store.add(company)
                        drafted += 1
                    except Exception as error:
                        self.log(f"  ! draft failed for {company.name}: {error}")
        if self.agent_mode:
            self.log("  left for your coding assistant (see AGENTS.md)")
        else:
            self.log(f"  {drafted} drafts written")
        return new

    def score(self, company: Company, text: str) -> bool:
        """Fill in the AI's assessment. Returns False if the company is rejected."""
        try:
            a = self.llm.qualify(company.name, company.website, text,
                                 company.emails_on_site, self.region, self.profile,
                                 self.remote, self.country)
        except Exception as error:
            self.log(f"  ! could not score {company.name}: {error}")
            return False
        return self.apply_assessment(company, a)

    def apply_assessment(self, company: Company, a: dict) -> bool:
        """Copy a fit assessment (from the API or a coding assistant) onto the company.

        Returns False, and remembers the rejection, if it isn't a fit at all.
        """
        remote = bool(a.get("offers_remote"))
        if self.remote == "only":
            place_ok = remote
        else:
            place_ok = a["in_region"] or (remote and self.remote == "also")
        if not (a["is_young_startup"] and place_ok and a["builds_software"]):
            reason = a.get("fit_reason", "not a fit")
            if a["is_young_startup"] and a["builds_software"] and not place_ok:
                reason = ("doesn't offer remote work" if self.remote == "only"
                          else "not in the search area") + f" ({reason})"
            self.store.reject(company.domain, reason)
            return False
        company.remote = "yes" if remote else "not stated"
        company.what_they_build = a["what_they_build"]
        company.stage = a["stage"]
        company.team_size = a["team_size"]
        company.tech_stack = a["tech_stack"]
        company.founders = a["founders"]
        # Never accept an email that wasn't actually found on the site.
        email = (a.get("contact_email") or "").strip().lower()
        if email in company.emails_on_site:
            company.contact_email = email
        company.fit_score = max(0, min(10, int(a["fit_score"])))
        company.fit_reason = a["fit_reason"]
        return True
