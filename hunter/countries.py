"""Supported countries, and turning the search area (a city, a state or a whole
country) and the remote setting into search settings."""

from __future__ import annotations

# Search phrases used in every country. {city} is filled in with the place being
# searched: the city, the state or the country.
ENGLISH_QUERIES = [
    "{city} startups list",
    "{city} software startup founded",
    "{city} AI startup",
    "{city} startup hiring developer",
]
# Added when remote work is wanted. {country} is filled in.
REMOTE_QUERIES = [
    "remote startup {country} hiring software developer",
    "remote-first startup {country}",
]
SEARCH_AREAS = ("city", "state", "country")

# name: DuckDuckGo search region, the country's own name, other names people may
# type, and phrases in the local language (they find far more local startups than
# English alone).
COUNTRIES = {
    "Austria": {"search_region": "at-de", "local_name": "Österreich", "aliases": ["at", "österreich"], "queries": [
        "Startup {city} Software gegründet", "Startups in {city} Liste", "{city} KI Startup"]},
    "Belgium": {"search_region": "be-nl", "local_name": "België", "aliases": ["be", "belgië", "belgique"], "queries": [
        "startups in {city} lijst", "startup {city} logiciel", "liste startups {city}"]},
    "Czechia": {"search_region": "cz-cs", "local_name": "Česko", "aliases": ["cz", "czech republic", "česko"], "queries": [
        "startupy {city} seznam", "startup {city} software", "{city} AI startup česko"]},
    "Denmark": {"search_region": "dk-da", "local_name": "Danmark", "aliases": ["dk", "danmark"], "queries": [
        "startups i {city}", "iværksættere {city} software", "{city} AI startup danmark"]},
    "Estonia": {"search_region": "ee-et", "local_name": "Eesti", "aliases": ["ee", "eesti"], "queries": [
        "idufirmad {city}", "{city} idufirma tarkvara"]},
    "Finland": {"search_region": "fi-fi", "local_name": "Suomi", "aliases": ["fi", "suomi"], "queries": [
        "startup-yritykset {city}", "{city} startup ohjelmisto"]},
    "France": {"search_region": "fr-fr", "local_name": "France", "aliases": ["fr"], "queries": [
        "liste startups {city}", "startup {city} logiciel", "startup IA {city}"]},
    "Germany": {"search_region": "de-de", "local_name": "Deutschland", "aliases": ["de", "deutschland"], "job_board": True,
                "queries": ["Startup {city} Software gegründet", "Startups in {city} Liste",
                            "{city} KI Startup", "{city} Ausgründung Startup Software"]},
    "Ireland": {"search_region": "ie-en", "local_name": "Ireland", "aliases": ["ie", "éire"], "queries": [
        "{city} tech startups Ireland"]},
    "Italy": {"search_region": "it-it", "local_name": "Italia", "aliases": ["it", "italia"], "queries": [
        "elenco startup {city}", "startup {city} software", "startup intelligenza artificiale {city}"]},
    "Netherlands": {"search_region": "nl-nl", "local_name": "Nederland", "aliases": ["nl", "nederland", "holland"], "queries": [
        "startups in {city} lijst", "startup {city} software", "{city} AI startup"]},
    "Poland": {"search_region": "pl-pl", "local_name": "Polska", "aliases": ["pl", "polska"], "queries": [
        "startupy {city} lista", "startup {city} oprogramowanie", "{city} startup AI"]},
    "Portugal": {"search_region": "pt-pt", "local_name": "Portugal", "aliases": ["pt"], "queries": [
        "startups em {city} lista", "startup {city} software", "startup inteligência artificial {city}"]},
    "Spain": {"search_region": "es-es", "local_name": "España", "aliases": ["es", "españa"], "queries": [
        "startups en {city} lista", "startup {city} software", "startup inteligencia artificial {city}"]},
    "Sweden": {"search_region": "se-sv", "local_name": "Sverige", "aliases": ["se", "sverige"], "queries": [
        "startups i {city}", "startup {city} mjukvara", "{city} AI startup"]},
    "Switzerland": {"search_region": "ch-de", "local_name": "Schweiz", "aliases": ["ch", "schweiz", "suisse"], "queries": [
        "Startup {city} Software gegründet", "Startups in {city} Liste", "startup {city} logiciel"]},
    "United Kingdom": {"search_region": "uk-en", "local_name": "United Kingdom", "aliases": ["uk", "gb", "england", "great britain"],
                       "queries": ["{city} tech startups UK"]},
}


def find_country(name: str) -> str | None:
    """'de', 'deutschland' or 'germany' -> 'Germany'. None if not supported."""
    wanted = (name or "").strip().lower()
    for country, info in COUNTRIES.items():
        if wanted == country.lower() or wanted in info["aliases"]:
            return country
    return None


def country_names(country: str) -> list[str]:
    """Names a website in this country is likely to mention, e.g. Germany, Deutschland."""
    info = COUNTRIES[country]
    # Two-letter codes like "de" are left out: they'd match almost any text.
    names = [country, info["local_name"]] + [a for a in info["aliases"] if len(a) > 3]
    unique = {}
    for name in names:  # drop duplicates like "Deutschland"/"deutschland", keep the order
        unique.setdefault(name.lower(), name)
    return list(unique.values())


def remote_setting(value) -> str:
    """config `remote` -> 'no', 'also' or 'only'. YAML turns false/no into False."""
    if value in (None, False) or str(value).strip().lower() in ("", "false", "no", "off"):
        return "no"
    if value is True or str(value).strip().lower() in ("true", "yes", "on", "also"):
        return "also"
    if str(value).strip().lower() == "only":
        return "only"
    raise ValueError(f"remote: {value!r} isn't valid in config.yaml. Use false, true or only.")


def apply_location(cfg: dict) -> list[str]:
    """Turn `country`, `search_area`, `city`/`state`, `nearby` and `remote` into the
    settings the pipeline uses.

    Fills in location_keywords, country_keywords, region, search_queries,
    search_region, remote and use_job_board. Old configs that set
    location_keywords and search_queries directly keep working. Returns notes to
    show the user.
    """
    notes = []
    cfg["remote"] = remote_setting(cfg.get("remote"))
    cfg["search_area"] = area = str(cfg.get("search_area") or "city").strip().lower()
    if "city" not in cfg and "country" not in cfg:  # old-style config
        cfg.setdefault("search_region", "de-de")
        cfg.setdefault("country_keywords", [])
        return notes
    if area not in SEARCH_AREAS:
        raise ValueError(f"search_area: {area!r} isn't valid. Use city, state or country.")
    country = find_country(cfg.get("country", ""))
    if country is None:
        raise ValueError(f"Country {cfg.get('country')!r} isn't supported. "
                         f"Use one of: {', '.join(COUNTRIES)}.")
    info = COUNTRIES[country]
    cfg["country"] = country
    city = str(cfg.get("city") or "").strip()
    state = str(cfg.get("state") or "").strip()
    nearby = list(cfg.get("nearby") or [])
    cfg["country_keywords"] = country_names(country)

    # What a website must mention to count as "in the area". For a city or state
    # that's never the whole country, or any site in the country would match.
    if area == "city":
        if not city:
            raise ValueError("search_area is city, so set city: in config.yaml.")
        place, keywords = city, [city, *nearby]
    elif area == "state":
        if not state:
            raise ValueError("search_area is state, so set state: in config.yaml.")
        place, keywords = state, [state, *([city] if city else []), *nearby]
    else:
        place, keywords = country, cfg["country_keywords"]
    cfg["location_keywords"] = list(dict.fromkeys(keywords))
    cfg["region"] = country if area == "country" else f"{place}, {country}"

    # Local-language phrases use the country's own name ("Deutschland").
    local_place = info["local_name"] if area == "country" else place
    phrases = [(p, local_place) for p in info["queries"]]
    phrases += [(p, place) for p in ENGLISH_QUERIES + list(cfg.get("extra_search_queries") or [])]
    if cfg["remote"] != "no":
        phrases += [(p, place) for p in REMOTE_QUERIES]
    queries = []
    for phrase, where in phrases:
        query = phrase.format(city=where, place=where, state=where, country=country)
        if query not in queries:
            queries.append(query)
    cfg["search_queries"] = queries
    cfg["search_region"] = info["search_region"]
    if cfg.get("use_job_board") and not info.get("job_board"):
        cfg["use_job_board"] = False
        notes.append("The job board only covers Germany, so it's skipped for "
                     f"{country}. Web searches still run.")
    if cfg["remote"] == "also":
        notes.append(f"Also keeping remote-friendly startups anywhere in {country}.")
    elif cfg["remote"] == "only":
        notes.append(f"Only keeping startups that offer remote work (anywhere in {country}).")
    return notes
