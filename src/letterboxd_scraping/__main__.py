import argparse
import csv
import os
import re
import time
from contextlib import suppress
from urllib.parse import urljoin

from bs4 import BeautifulSoup
from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import TimeoutException, NoSuchElementException


# Regex to identify film links like /film/the-thing/
FILM_HREF_RE = re.compile(r"^/film/[^/]+/?$")

def build_driver(user_agent: str, headful: bool) -> webdriver.Chrome:
    """
    Create and return a Chrome WebDriver.
    - Sets headless/headful mode.
    - Adds a custom User-Agent (good scraping etiquette).
    - Fixes a reasonable window size for consistent DOM rendering.
    """
    opts = Options()
    if not headful:
        opts.add_argument("--headless=new")
    opts.add_argument("--disable-gpu")
    opts.add_argument("--window-size=1280,1000")
    if user_agent:
        opts.add_argument(f"--user-agent={user_agent}")
    return webdriver.Chrome(options=opts)

def wait_dom_ready(driver, timeout=25):
    """
    Wait until the page reports 'document.readyState == complete'.
    """
    WebDriverWait(driver, timeout).until(
        lambda d: d.execute_script("return document.readyState") == "complete"
    )

def polite_delay(base_delay: float):
    """
    Pause between requests to avoid hammering the server.
    """
    if base_delay and base_delay > 0:
        time.sleep(base_delay)

def accept_cookies_if_any(driver):
    """
    Best-effort attempt to accept a cookie/consent banner if it appears.
    We try several common selectors and ignore failures gracefully.
    """
    for by, sel in [
        (By.CSS_SELECTOR, "button#onetrust-accept-btn-handler"),
        (By.CSS_SELECTOR, "button[aria-label*='Accept' i]"),
        (By.XPATH, "//button[contains(., 'Accept') or contains(., 'I agree')]"),
        (By.XPATH, "//button[contains(., 'Aceptar') or contains(., 'De acuerdo')]"),
        # Funding Choices (Google) style
        (By.CSS_SELECTOR, "button.fc-button.fc-cta-consent.fc-primary-button"),
        (By.XPATH, "//button[contains(., 'Consent')] or contains(., 'Consiento')]"),
    ]:
        with suppress(Exception):
            btn = WebDriverWait(driver, 3).until(EC.element_to_be_clickable((by, sel)))
            driver.execute_script("arguments[0].click();", btn)
            break

def normalize_list_url(u: str) -> str:
    """
    Ensure a public list URL by removing trailing '/edit' and extra slashes.
    """
    return re.sub(r"/edit/?$", "/", u.rstrip("/"))

def list_detail_url(u: str) -> str:
    """
    Produce the '/detail/' variant of a list URL (denser layout with all items).
    """
    base = normalize_list_url(u)
    return base + "/detail/"


def clean_title_and_year(raw: str):
    """
    Normalize the movie title string:
    - Remove helper phrases like 'Watch this film?' (as some anchors include them).
    - Extract a '(YYYY)' suffix if present.
    Returns (title, year_or_None).
    """
    if not raw:
        return None, None
    # Remove 'Watch this film?' noise (case-insensitive)
    txt = re.sub(r"\bWatch this film\?\b", "", raw, flags=re.I).strip()
    # Normalize whitespace
    txt = re.sub(r"\s+", " ", txt).strip()
    # Capture optional year at the end: 'Title (1999)'
    m = re.match(r"^(.*?)(?:\s*\((\d{4})\))?$", txt)
    title = m.group(1).strip() if m else txt
    year = m.group(2) if m else None
    return title, year


def login(driver, username: str, password: str, delay: float):
    """
    Log into Letterboxd:
    - Open sign-in page
    - Fill username/password
    - Click submit and wait for some navigation/URL change
    If it times out, continue as guest (public lists only).
    """
    polite_delay(delay)
    driver.get("https://letterboxd.com/sign-in/")
    wait_dom_ready(driver)
    accept_cookies_if_any(driver)

    try:
        # Fill username and password fields
        user_field = WebDriverWait(driver, 15).until(EC.presence_of_element_located((By.NAME, "username")))
        user_field.clear()
        user_field.send_keys(username)

        pwd_field = WebDriverWait(driver, 15).until(EC.presence_of_element_located((By.NAME, "password")))
        pwd_field.clear()
        pwd_field.send_keys(password)

        # Click the form submit button
        sign_in_btn = WebDriverWait(driver, 10).until(
            EC.element_to_be_clickable((By.CSS_SELECTOR, "button[type='submit'], button.button.-action"))
        )
        sign_in_btn.click()

        # Basic confirmation (URL contains 'letterboxd.com')
        WebDriverWait(driver, 15).until(EC.url_contains("letterboxd.com"))
        print("✅ Logged in successfully!")
    except TimeoutException:
        # If login fails/times out, proceed without throwing to keep scraping public data
        print("⚠️ Login form not found or timed out. Proceeding as guest (public lists only).")

def discover_lists(driver, username: str, delay: float):
    """
    Open '/{username}/lists/' and parse available lists.
    Returns a list of dicts: {'title', 'url'}.
    Follows pagination if present.
    """
    polite_delay(delay)
    base_url = f"https://letterboxd.com/{username}/lists/"
    current_url = base_url
    all_lists = []

    while True:
        driver.get(current_url)
        wait_dom_ready(driver)
        accept_cookies_if_any(driver)

        # Parse page and extract list h2 headers with anchor tags
        soup = BeautifulSoup(driver.page_source, "html.parser")
        page_lists = []
        for h2 in soup.find_all("h2", class_="name prettify"):
            a = h2.find("a")
            if a and a.get("href"):
                page_lists.append({
                    "title": a.get_text(strip=True),
                    "url": urljoin("https://letterboxd.com", a["href"]),
                })

        all_lists.extend(page_lists)
    
    # Try to find next button
        try:
                next_btn = driver.find_element(By.CSS_SELECTOR, "a.next, a.next-page")
                # Stop if next is disabled
                if "disabled" in (next_btn.get_attribute("class") or ""):
                    break
                before = driver.current_url
                polite_delay(delay)
                next_btn.click()
                # Wait until the previous button reference becomes stale (page changed)
                with suppress(Exception):
                    WebDriverWait(driver, 10).until(EC.staleness_of(next_btn))
                after = driver.current_url
                if after == before:
                    break
        except (NoSuchElementException, TimeoutException):
            break

    return all_lists

def anchors_to_films(html: str):
    """
    From any page layout:
    - Scan every <a href="...">.
    - Keep those matching /film/<slug>/.
    - Build clean records with 'title', 'url', and an optional 'year_guess'.
    We prefer aria-label for clean titles; otherwise strip inner <span> noise.
    """
    soup = BeautifulSoup(html, "html.parser")
    films = []

    for a in soup.select("a[href]"):
        href = (a.get("href") or "").split("#")[0].split("?")[0]
        if FILM_HREF_RE.match(href):
            url = urljoin("https://letterboxd.com", href)

            # Try aria-label first (often clean and direct)
            raw = None
            if a.has_attr("aria-label"):
                raw = a["aria-label"]
            else:
                # Remove noisy spans inside anchors (e.g., 'Watch this film?')
                for span in a.select("span"):
                    span.decompose()
                # Then get the remaining text content
                raw = a.get_text(strip=True)

            # Fallbacks if still empty: use title attr or slug as a last resort
            if not raw:
                raw = a.get("title") or href.split("/film/")[-1].replace("-", " ").strip().rstrip("/")

            # Normalize title and optionally extract '(YYYY)'
            title, year_guess = clean_title_and_year(raw)
            films.append({"title": title, "url": url, "year_guess": year_guess})

    # Deduplicate by URL (preserve first occurrence order)
    seen, out = set(), []
    for f in films:
        if f["url"] in seen:
            continue
        seen.add(f["url"])
        out.append(f)
    return out

def collect_movies_from_list(driver, list_title: str, list_url: str, delay: float):
    """
    Collect all movies from a single list:
    - Try '/detail/' view first (usually contains all items).
    - Fallback to the normal list view if needed.
    - Follow pagination (a.next / a.next-page) until exhausted.
    - Deduplicate results across pages.
    Returns: [{'title','url','year_guess'}, ...]
    """
    collected = []

    # Try detail view first, then normal view
    for target in [list_detail_url(list_url), normalize_list_url(list_url)]:
        polite_delay(delay)
        driver.get(target)
        wait_dom_ready(driver)
        accept_cookies_if_any(driver)

        # Wait briefly until at least one film anchor is present (best effort)
        with suppress(Exception):
            WebDriverWait(driver, 10).until(
                lambda d: len(d.find_elements(By.CSS_SELECTOR, "a[href^='/film/']")) > 0
            )

        # Parse current page films
        page_movies = anchors_to_films(driver.page_source)
        if page_movies:
            collected.extend(page_movies)

        # Try to follow pagination (if present)
        while True:
            try:
                next_btn = driver.find_element(By.CSS_SELECTOR, "a.next, a.next-page")
                # Stop if next is disabled
                if "disabled" in (next_btn.get_attribute("class") or ""):
                    break
                before = driver.current_url
                polite_delay(delay)
                next_btn.click()
                # Wait until the previous button reference becomes stale (page changed)
                with suppress(Exception):
                    WebDriverWait(driver, 10).until(EC.staleness_of(next_btn))
                after = driver.current_url
                if after == before:
                    break
                # Collect movies in the new page
                page_movies = anchors_to_films(driver.page_source)
                collected.extend(page_movies)
            except (NoSuchElementException, TimeoutException):
                break

        # If we found anything in this view, no need to try the fallback
        if collected:
            break

    # Final per-list deduplication by URL
    seen, unique = set(), []
    for m in collected:
        if m["url"] in seen:
            continue
        seen.add(m["url"])
        unique.append(m)

    print(f"List: {list_title} -> {len(unique)} movies")
    return unique


def enrich_movie(driver, movie_url: str, delay: float):
    """
    Visit a movie page and extract:
    - 'year' (from common selectors)
    - 'avg_rating' (visible text or meta 'content' if present)
    - 'viewers' (total from the "production-statistic -watches" class)
    - 'runtime' (in minutes)
    """
    polite_delay(delay)
    driver.get(movie_url)
    wait_dom_ready(driver)
    soup = BeautifulSoup(driver.page_source, "html.parser")

    # Try a few likely selectors for year and rating
    year = soup.select_one("a[href*='/films/year/'], .releaseyear, .releasedate a")
    rating = soup.select_one("[data-average-rating], .average-rating, span.average_rating")
    # Extract number of viewers
    viewers = (soup.select_one(".production-statistic.-watches") or {}).get("aria-label")
    viewers = re.search(r'(\d[\d,]*)', viewers).group(1) if viewers else None
    # Extract runtime
    runtime = (soup.select_one(".text-link.text-footer") or {}).get_text(strip=True)
    runtime = re.search(r'(\d+)', runtime or "")
    runtime = runtime.group(1) if runtime else None

    return {
        "year": year.get_text(strip=True) if year else None,
        "avg_rating": (
            rating.get_text(strip=True)
            if rating and rating.name != "meta"
            else (rating.get("content") if rating else None)
        ),
        "viewers": viewers,
        "runtime": runtime
    }

def tmdb_data(driver, movie_url: str, delay: float):
    """
    Follow link from movie to its TMDB site and extract:
    - 'budget' (in dollars)
    - 'revenue' (in dollars)
    """
    polite_delay(delay)
    driver.get(movie_url)
    wait_dom_ready(driver)

    #  Find TMDB button and follow link
    tmdb_button = driver.find_element(By.CSS_SELECTOR, ".micro-button.track-event[data-track-action='TMDB']")
    tmdb_url = tmdb_button.get_attribute("href")
    driver.get(tmdb_url)
    wait_dom_ready(driver)

    soup = BeautifulSoup(driver.page_source, "html.parser")

    # Extract budget
    budget_tag = None
    for p in soup.find_all('p'):
        if 'Presupuesto' in p.get_text() or 'Budget' in p.get_text():
            budget_tag = p
            break
    
    if budget_tag:
        budget = budget_tag.get_text(strip=True)
        budget = re.sub(r'[^\d,\.]', '', budget)

    else:
        budget= None

    # Extract revenue
    revenue_tag = None
    for p in soup.find_all('p'):
        if 'Ingresos' in p.get_text() or 'Revenue' in p.get_text():
            revenue_tag = p
            break

    if revenue_tag:
        revenue = revenue_tag.get_text(strip=True)
        revenue = re.sub(r'[^\d,\.]', '', revenue)
    
    else:
        revenue = None

    return {
        "budget": budget,
        "revenue": revenue
    }

# License snippets for the dataset (code has its own LICENSE file)
CC_BY_4 = (
    "Dataset License: CC BY 4.0 (Creative Commons Attribution 4.0 International)\n"
    "You are free to share and adapt with attribution.\n"
    "https://creativecommons.org/licenses/by/4.0/\n"
)
ODC_BY = (
    "Dataset License: ODC-By 1.0 (Open Data Commons Attribution)\n"
    "You are free to share and adapt with attribution.\n"
    "https://opendatacommons.org/licenses/by/\n"
)

def write_dataset_csv(rows, out_path: str):
    """
    Write the final dataset to a CSV file with UTF-8 encoding.
    Creates the parent folder if it does not exist.
    """
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        # Header row
        w.writerow(["list_title", "film_title", "film_year", "avg_rating", "viewers", "runtime", "budget", "revenue", "film_url"])
        # Data rows
        for r in rows:
            w.writerow([r["list_title"], r["film_title"], r["film_year"], r["avg_rating"], r["viewers"],
                         r["runtime"], r["budget"], r["revenue"] , r["film_url"]])
    print(f"💾 CSV saved: {out_path}")

def write_dataset_license(out_dir: str, license_code: str):
    """
    Create DATASET_LICENSE.txt next to the CSV, with the chosen license note
    (CC BY 4.0 by default, or ODC-By if requested).
    """
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, "DATASET_LICENSE.txt")
    text = CC_BY_4 if license_code.lower() == "cc-by-4.0" else ODC_BY
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    print(f"📄 License note written: {path}")

# =========================
# Main
# =========================

def main():
    """
    CLI entrypoint:
    - Parse arguments (credentials, output, delays, UA, headful/headless, dataset license).
    - Run login → list discovery → movie collection → enrichment → CSV + license.
    - Always quit the driver in a finally block.
    """
    parser = argparse.ArgumentParser(description="Letterboxd scraper (login, etiquette, modular, licensed).")
    parser.add_argument("--username", required=True, help="Letterboxd username.")
    parser.add_argument("--password", required=False, help="Letterboxd password.")
    parser.add_argument("--out", default="dataset/movies.csv", help="CSV output path (default: dataset/movies.csv).")
    parser.add_argument("--delay", type=float, default=1.0, help="Delay (seconds) between requests.")
    parser.add_argument("--user-agent", default="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121 Safari/537.36",
                        help="Custom User-Agent string.")
    parser.add_argument("--headful", action="store_true", help="Show Chrome window.")
    parser.add_argument("--license", default="CC-BY-4.0", choices=["CC-BY-4.0", "ODC-By"],
                        help="Dataset license note to write next to the CSV.")
    args = parser.parse_args()

    # Build a configured Chrome driver
    driver = build_driver(args.user_agent, args.headful)

    try:
        # 1) Login with credentials if provided
        if args.password:
            login(driver, args.username, args.password, args.delay)

        # 2) Discover all lists for the account
        lists = discover_lists(driver, args.username, args.delay)
        print(f"Lists found: {len(lists)}")

        # 3) Collect movies across all lists with global deduplication by URL
        all_movies, global_seen = [], set()
        for lst in lists:
            per_list = collect_movies_from_list(driver, lst["title"], lst["url"], args.delay)
            for m in per_list:
                if m["url"] in global_seen:
                    continue
                global_seen.add(m["url"])
                all_movies.append({
                    "list_title": lst["title"],
                    "title": m["title"],
                    "url": m["url"],
                    "year_guess": m.get("year_guess"),
                })

        print(f"\nTotal unique movies: {len(all_movies)}")

        # 4) Enrich each movie with details from its page,
        #    prefer extracted page year; fall back to parsed '(YYYY)' from title
        final_rows = []
        for m in all_movies:
            info = enrich_movie(driver, m["url"], args.delay)
            final_year = info["year"] or m.get("year_guess")
            tmdb = tmdb_data(driver, m["url"], args.delay)
            final_rows.append({
                "list_title": m["list_title"],
                "film_title": m["title"],
                "film_year": final_year,
                "avg_rating": info["avg_rating"],
                "viewers": info["viewers"],
                "runtime": info["runtime"],
                "budget": tmdb["budget"],
                "revenue": tmdb["revenue"],
                "film_url": m["url"],
            })

        # 5) Persist dataset and dataset license
        write_dataset_csv(final_rows, args.out)
        write_dataset_license(os.path.dirname(args.out), args.license)

        print("\n✅ Done! Dataset ready.")
    finally:
        # Ensure the browser is closed even if an error occurs
        driver.quit()

if __name__ == "__main__":
    main()
