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

# =========================
# Config & generic helpers
# =========================

FILM_HREF_RE = re.compile(r"^/film/[^/]+/?$")  # pattern for /film/<slug>/

def build_driver(user_agent: str, headful: bool) -> webdriver.Chrome:
    """Create a Chrome WebDriver with user-agent and headless/headful mode."""
    opts = Options()
    if not headful:
        opts.add_argument("--headless=new")
    opts.add_argument("--disable-gpu")
    opts.add_argument("--window-size=1280,1000")
    if user_agent:
        opts.add_argument(f"--user-agent={user_agent}")
    return webdriver.Chrome(options=opts)

def wait_dom_ready(driver, timeout=25):
    """Wait until the page is fully loaded (document.readyState == 'complete')."""
    WebDriverWait(driver, timeout).until(
        lambda d: d.execute_script("return document.readyState") == "complete"
    )

def polite_delay(base_delay: float):
    """Polite delay between requests (good scraping etiquette)."""
    if base_delay and base_delay > 0:
        time.sleep(base_delay)

def accept_cookies_if_any(driver):
    """Best-effort cookie consent dismissal. Ignore failures gracefully."""
    for by, sel in [
        (By.CSS_SELECTOR, "button#onetrust-accept-btn-handler"),
        (By.CSS_SELECTOR, "button[aria-label*='Accept' i]"),
        (By.XPATH, "//button[contains(., 'Accept') or contains(., 'I agree')]"),
        (By.XPATH, "//button[contains(., 'Aceptar') or contains(., 'De acuerdo')]"),
    ]:
        with suppress(Exception):
            btn = WebDriverWait(driver, 3).until(EC.element_to_be_clickable((by, sel)))
            driver.execute_script("arguments[0].click();", btn)
            break

def normalize_list_url(u: str) -> str:
    """Ensure a public list URL (remove trailing /edit, strip trailing slashes)."""
    return re.sub(r"/edit/?$", "/", u.rstrip("/"))

def list_detail_url(u: str) -> str:
    """Return the /detail/ view for a list."""
    base = normalize_list_url(u)
    return base + "/detail/"

# =========================
# Title & year normalization
# =========================

def clean_title_and_year(raw: str):
    """
    Normalize anchor text:
    - Remove trailing helper phrases (e.g., 'Watch this film?').
    - Extract '(YYYY)' if present.
    Returns (title, year_or_None).
    """
    if not raw:
        return None, None
    txt = re.sub(r"\bWatch this film\?\b", "", raw, flags=re.I).strip()
    txt = re.sub(r"\s+", " ", txt).strip()
    m = re.match(r"^(.*?)(?:\s*\((\d{4})\))?$", txt)
    title = m.group(1).strip() if m else txt
    year = m.group(2) if m else None
    return title, year

# =========================
# Login
# =========================

def login(driver, username: str, password: str, delay: float):
    """Log into Letterboxd using given credentials (simple, works for standard form)."""
    polite_delay(delay)
    driver.get("https://letterboxd.com/sign-in/")
    wait_dom_ready(driver)
    accept_cookies_if_any(driver)

    try:
        user_field = WebDriverWait(driver, 15).until(EC.presence_of_element_located((By.NAME, "username")))
        user_field.clear()
        user_field.send_keys(username)

        pwd_field = WebDriverWait(driver, 15).until(EC.presence_of_element_located((By.NAME, "password")))
        pwd_field.clear()
        pwd_field.send_keys(password)

        sign_in_btn = WebDriverWait(driver, 10).until(
            EC.element_to_be_clickable((By.CSS_SELECTOR, "button[type='submit'], button.button.-action"))
        )
        sign_in_btn.click()

        WebDriverWait(driver, 15).until(EC.url_contains("letterboxd.com"))
        print("✅ Logged in successfully!")
    except TimeoutException:
        print("⚠️ Login form not found or timed out. Proceeding as guest (public lists only).")

# =========================
# Scraping steps
# =========================

def discover_lists(driver, username: str, delay: float):
    """Open /<username>/lists/ and collect available list titles + URLs."""
    polite_delay(delay)
    driver.get(f"https://letterboxd.com/{username}/lists/")
    wait_dom_ready(driver)
    accept_cookies_if_any(driver)

    soup = BeautifulSoup(driver.page_source, "html.parser")
    lists = []
    for h2 in soup.find_all("h2", class_="name prettify"):
        a = h2.find("a")
        if a and a.get("href"):
            lists.append({
                "title": a.get_text(strip=True),
                "url": urljoin("https://letterboxd.com", a["href"]),
            })
    return lists

def anchors_to_films(html: str):
    """
    Extract movies from ANY view by scanning all anchors to /film/<slug>/.
    Returns list of dicts: {'title','url','year_guess'} (year from '(YYYY)' if present).
    """
    soup = BeautifulSoup(html, "html.parser")
    films = []

    for a in soup.select("a[href]"):
        href = (a.get("href") or "").split("#")[0].split("?")[0]
        if FILM_HREF_RE.match(href):
            url = urljoin("https://letterboxd.com", href)

            # --- CLEAN TITLE SAFELY ---
            raw = None

            # Prefer aria-label (cleanest)
            if a.has_attr("aria-label"):
                raw = a["aria-label"]
            else:
                # Remove inner spans like <span>Watch this film?</span>
                for span in a.select("span"):
                    span.decompose()
                # Then get remaining visible text
                raw = a.get_text(strip=True)

            # Fallbacks: use 'title' attribute or slug if still empty
            if not raw:
                raw = a.get("title") or href.split("/film/")[-1].replace("-", " ").strip()

            # Clean up and extract year
            title, year_guess = clean_title_and_year(raw)
            films.append({"title": title, "url": url, "year_guess": year_guess})

    # Deduplicate by URL preserving order
    seen, out = set(), []
    for f in films:
        if f["url"] in seen:
            continue
        seen.add(f["url"])
        out.append(f)
    return out

def collect_movies_from_list(driver, list_title: str, list_url: str, delay: float):
    """
    Visit a list in /detail/ first, fall back to normal view if needed,
    return unique movies [{'title','url','year_guess'}].
    """
    collected = []

    for target in [list_detail_url(list_url), normalize_list_url(list_url)]:
        polite_delay(delay)
        driver.get(target)
        wait_dom_ready(driver)
        accept_cookies_if_any(driver)

        with suppress(Exception):
            WebDriverWait(driver, 10).until(
                lambda d: len(d.find_elements(By.CSS_SELECTOR, "a[href^='/film/']")) > 0
            )

        page_movies = anchors_to_films(driver.page_source)
        if page_movies:
            collected.extend(page_movies)

        # Try pagination if available
        while True:
            try:
                next_btn = driver.find_element(By.CSS_SELECTOR, "a.next, a.next-page")
                if "disabled" in (next_btn.get_attribute("class") or ""):
                    break
                before = driver.current_url
                polite_delay(delay)
                next_btn.click()
                with suppress(Exception):
                    WebDriverWait(driver, 10).until(EC.staleness_of(next_btn))
                after = driver.current_url
                if after == before:
                    break
                page_movies = anchors_to_films(driver.page_source)
                collected.extend(page_movies)
            except (NoSuchElementException, TimeoutException):
                break

        if collected:
            break  # stop after first successful view

    # Deduplicate across pages
    seen, unique = set(), []
    for m in collected:
        if m["url"] in seen:
            continue
        seen.add(m["url"])
        unique.append(m)

    print(f"List: {list_title} -> {len(unique)} movies")
    return unique

def enrich_movie(driver, movie_url: str, delay: float):
    """Visit movie page and extract year & average rating (if available)."""
    polite_delay(delay)
    driver.get(movie_url)
    wait_dom_ready(driver)
    soup = BeautifulSoup(driver.page_source, "html.parser")

    year = soup.select_one("a[href*='/films/year/'], .releaseyear, .releasedate a")
    rating = soup.select_one("[data-average-rating], .average-rating, span.average_rating")

    return {
        "year": year.get_text(strip=True) if year else None,
        "avg_rating": (
            rating.get_text(strip=True)
            if rating and rating.name != "meta"
            else (rating.get("content") if rating else None)
        ),
    }

# =========================
# Output (CSV + license)
# =========================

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
    """Write the dataset to CSV (UTF-8)."""
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["list_title", "film_title", "film_year", "film_url", "avg_rating"])
        for r in rows:
            w.writerow([r["list_title"], r["film_title"], r["film_year"], r["film_url"], r["avg_rating"]])
    print(f"💾 CSV saved: {out_path}")

def write_dataset_license(out_dir: str, license_code: str):
    """Create a DATASET_LICENSE.txt with the chosen license note."""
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
    parser = argparse.ArgumentParser(description="Letterboxd scraper (login, etiquette, modular, licensed).")
    parser.add_argument("--username", required=True, help="Letterboxd username.")
    parser.add_argument("--password", required=True, help="Letterboxd password.")
    parser.add_argument("--out", default="dataset/movies.csv", help="CSV output path (default: dataset/movies.csv).")
    parser.add_argument("--delay", type=float, default=1.0, help="Delay (seconds) between requests.")
    parser.add_argument("--user-agent", default="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121 Safari/537.36",
                        help="Custom User-Agent string.")
    parser.add_argument("--headful", action="store_true", help="Show Chrome window.")
    parser.add_argument("--license", default="CC-BY-4.0", choices=["CC-BY-4.0", "ODC-By"],
                        help="Dataset license note to write next to the CSV.")
    args = parser.parse_args()

    driver = build_driver(args.user_agent, args.headful)

    try:
        # 1) Login
        login(driver, args.username, args.password, args.delay)

        # 2) Discover lists
        lists = discover_lists(driver, args.username, args.delay)
        print(f"Lists found: {len(lists)}")

        # 3) Collect movies (dedup globally by URL)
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

        # 4) Enrich with per-movie details and build final rows
        final_rows = []
        for m in all_movies:
            info = enrich_movie(driver, m["url"], args.delay)
            final_year = info["year"] or m.get("year_guess")  # prefer page year; fallback to parsed
            final_rows.append({
                "list_title": m["list_title"],
                "film_title": m["title"],
                "film_year": final_year,
                "film_url": m["url"],
                "avg_rating": info["avg_rating"],
            })

        # 5) Save CSV + dataset license note
        write_dataset_csv(final_rows, args.out)
        write_dataset_license(os.path.dirname(args.out), args.license)

        print("\n✅ Done! Dataset ready for Zenodo.")
    finally:
        driver.quit()

if __name__ == "__main__":
    main()
