import hashlib
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

import numpy as np
import requests
import wikipedia
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response
from google import genai
from google.genai import types
from pydantic import BaseModel
from supabase import Client, create_client

load_dotenv()

REQUIRED_VARS = ["SUPABASE_URL", "SUPABASE_SERVICE_ROLE_KEY", "GEMINI_API_KEY"]
missing_vars = [v for v in REQUIRED_VARS if not os.environ.get(v)]
if missing_vars:
    raise RuntimeError(f"Missing required environment variables: {', '.join(missing_vars)}")

app = FastAPI(title="ChronoScape 3D Backend", version="3.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# ==========================================
# CURATED MUSEUM & NATIONAL LIBRARY ENDPOINTS
# (Zero Wikimedia Commons Image Scraping)
# ==========================================
VAM_URL = "https://api.vam.ac.uk/v2/objects/search"
MET_SEARCH_URL = "https://collectionapi.metmuseum.org/public/collection/v1/search"
MET_OBJECT_URL = "https://collectionapi.metmuseum.org/public/collection/v1/objects"
HARVARD_URL = "https://api.harvardartmuseums.org/object"
SI_URL = "https://api.si.edu/openaccess/api/v1.0/search"
EUROPEANA_URL = "https://api.europeana.eu/record/v2/search.json"
LOC_URL = "https://www.loc.gov/pictures/search/"

HEADERS = {
    "User-Agent": "ChronoScape3D/3.0 (https://github.com/reyanmuzamil/mobile-app-project; reyanmuzamil4@gmail.com)"
}
wikipedia.set_user_agent(HEADERS["User-Agent"])

# Non-architectural museum ephemera to exclude
EXCLUDED_MUSEUM_ITEMS = (
    "menu", "receipt", "invoice", "ticket", "postage", "stamp", "coin",
    "banknote", "currency", "medal", "button", "spoon", "fork", "saucer",
    "shoe", "book cover", "title page", "table of contents", "logo", "diagram"
)

PAINTING_TERMS = (
    "painting", "watercolor", "watercolour", "oil on canvas", "gouache",
    "miniature", "engraving", "lithograph", "etching", "aquatint",
    "sketch", "drawing", "illustration", "print", "fresco", "mural"
)

HISTORICAL_ALIASES = {
    "Badshahi Mosque": ["Badshahi Masjid", "Badshahi Mosque", "Mosque Lahore"],
    "Lahore Fort": ["Lahore Fort", "Shahi Qila", "Fort of Lahore", "Citadel Lahore"],
    "Baltit Fort": ["Baltit Fort", "Baltit Hunza", "Kanjut"],
    "Altit Fort": ["Altit Fort", "Altit Hunza"],
    "Shigar Fort": ["Shigar Fort", "Shigar Baltistan"],
    "Rohtas Fort": ["Rohtas Fort", "Rhotas Fort"],
    "Derawar Fort": ["Derawar Fort", "Dirawar Fort"],
}

COLONIAL_TERM_MAP = {
    "hunza": ["Kanjut", "Hunza"],
    "baltit": ["Baltit", "Kanjut", "Hunza"],
    "altit": ["Altit", "Hunza"],
    "skardu": ["Skardo", "Baltistan", "Skardu"],
    "shigar": ["Shigar", "Baltistan"],
    "khaplu": ["Khapalu", "Baltistan", "Khaplu"],
    "gilgit": ["Gilgit", "Dardistan"],
    "chitral": ["Chitral", "Kashkar"],
    "swat": ["Swat", "Udyana"],
    "lahore": ["Lahore", "Lahoar"],
    "peshawar": ["Peshawar", "Peshawur"],
    "attabad": ["Attabad", "Hunza Valley", "Gojal"],
}

REGIONAL_FALLBACKS = {
    "Badshahi Mosque": "Lahore",
    "Lahore Fort": "Lahore",
    "Baltit Fort": "Hunza",
    "Altit Fort": "Hunza",
    "Shigar Fort": "Baltistan",
    "Rohtas Fort": "Punjab",
    "Derawar Fort": "Bahawalpur",
    "Eiffel Tower": "Paris",
    "Colosseum": "Rome",
    "Taj Mahal": "Agra",
}

supabase_client: Client = create_client(
    os.environ["SUPABASE_URL"],
    os.environ["SUPABASE_SERVICE_ROLE_KEY"],
)
genai_client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])


# ==========================================
# REQUEST MODELS
# ==========================================
class ExploreRequest(BaseModel):
    name: str
    lat: float
    lon: float
    region_hint: Optional[str] = None
    wikidata_id: Optional[str] = None
    media_filter: Optional[str] = "all"  # "all", "paintings", or "photos"
    force_refresh: Optional[bool] = False


class AskRequest(BaseModel):
    landmark_name: str
    lat: float
    lon: float
    question: str
    era_filter: Optional[int] = None


# ==========================================
# TEXT, ALIAS & VALIDATION HELPERS
# ==========================================
def clean_html(raw_html: str) -> str:
    if not raw_html:
        return ""
    return re.sub(r"<.*?>", "", str(raw_html)).strip()


def extract_year(raw_date: str) -> Optional[int]:
    if not raw_date:
        return None
    match = re.search(r"\b(1[0-9]\d{2}|20\d{2})\b", str(raw_date))
    return int(match.group(1)) if match else None


def first_item(val, default=""):
    if isinstance(val, list) and len(val) > 0:
        return val[0]
    return val if val else default


def normalize_landmark_name(raw_name: str) -> tuple[str, list[str]]:
    """
    Turns Mapbox strings like 'Lahore Fort (Shahi Qila), Lahore'
    into canonical 'Lahore Fort' + extra aliases ['Shahi Qila'].
    """
    extra_aliases = [m.strip() for m in re.findall(r"\((.*?)\)", raw_name) if m.strip()]
    cleaned = re.sub(r"\(.*?\)", "", raw_name).split(",")[0].strip()
    return cleaned or raw_name.strip(), extra_aliases


def generate_search_aliases(raw_name: str) -> list[str]:
    canonical, paren_aliases = normalize_landmark_name(raw_name)
    aliases = list(HISTORICAL_ALIASES.get(canonical, [canonical]))
    if canonical not in aliases:
        aliases.insert(0, canonical)

    for pa in paren_aliases:
        if pa not in aliases:
            aliases.insert(1, pa)

    lower_name = canonical.lower()
    for key, variants in COLONIAL_TERM_MAP.items():
        if key in lower_name:
            for v in variants:
                if v not in aliases:
                    aliases.append(v)

    return aliases[:5]


def is_valid_museum_item(
    title: str,
    description: str,
    required_phrases: list[str],
    paintings_only: bool = False,
) -> bool:
    """
    Ensures every item returned by a museum API:
    1. Is not a coin, stamp, menu, or utensil.
    2. Contains at least one exact phrase from required_phrases in its title or description.
    3. Matches painting/drawing/print media cues when paintings_only=True.
    """
    combined = f"{title} {description}".lower()

    if any(bad in combined for bad in EXCLUDED_MUSEUM_ITEMS):
        return False

    phrases = [p.lower().strip() for p in required_phrases if len(p.strip()) >= 4]
    if phrases and not any(phrase in combined for phrase in phrases):
        return False

    if paintings_only and not any(pt in combined for pt in PAINTING_TERMS):
        return False

    return True


def detect_media_type(title: str, description: str, year: Optional[int]) -> str:
    combined = f"{title} {description}".lower()
    if any(pt in combined for pt in PAINTING_TERMS):
        return "painting"
    if year and year < 1855:
        return "painting"
    return "image"


def get_embeddings_batch(texts: list[str]) -> list[list[float]]:
    if not texts:
        return []
    for attempt in range(3):
        try:
            response = genai_client.models.embed_content(
                model="gemini-embedding-001",
                contents=texts,
                config=types.EmbedContentConfig(output_dimensionality=768),
            )
            vectors = []
            for emb in response.embeddings:
                vec = np.array(emb.values, dtype=np.float32)
                norm = np.linalg.norm(vec)
                if norm > 0:
                    vec = vec / norm
                vectors.append(vec.tolist())
            return vectors
        except Exception as e:
            if "429" in str(e) and attempt < 2:
                time.sleep(65)
            else:
                raise e


# ==========================================
# 6 CURATED MUSEUM & NATIONAL LIBRARY FETCHERS
# ==========================================
def fetch_vam(query: str, required_phrases: list[str], paintings_only: bool = False, limit: int = 6) -> list[dict]:
    """Victoria & Albert Museum (London) - rich in South Asian & European paintings/prints."""
    results = []
    try:
        params = {
            "q": f'"{query}"',
            "images_exist": 1,
            "page_size": limit + 6,
            "year_made_to": 1935,
        }
        if paintings_only:
            params["kw_object_type"] = "Painting"

        resp = requests.get(VAM_URL, params=params, headers=HEADERS, timeout=10).json()
        for rec in resp.get("records", []):
            img_id = rec.get("_primaryImageId")
            sys_num = rec.get("systemNumber", "")
            if not img_id:
                continue

            obj_type = rec.get("objectType", "")
            title_clean = clean_html(rec.get("_primaryTitle") or obj_type or query)[:200]
            place = rec.get("_primaryPlace", "")
            date_txt = str(rec.get("_primaryDate", ""))
            desc_clean = f"{obj_type} | {place} | {date_txt}"[:500]

            if not is_valid_museum_item(title_clean, desc_clean, required_phrases, paintings_only):
                continue

            year = extract_year(date_txt)
            m_type = "painting" if paintings_only else detect_media_type(title_clean, desc_clean, year)
            results.append({
                "source": "vam",
                "source_id": sys_num or img_id,
                "title": title_clean,
                "description": desc_clean,
                "media_type": m_type,
                "year_start": year,
                "year_end": year,
                "image_url": f"https://framemark.vam.ac.uk/collections/{img_id}/full/!800,800/0/default.jpg",
                "thumb_url": f"https://framemark.vam.ac.uk/collections/{img_id}/full/!300,300/0/default.jpg",
                "license": "V&A Open Access",
                "attribution": "Victoria and Albert Museum, London",
                "source_url": f"https://collections.vam.ac.uk/item/{sys_num}",
                "badge": "V&A Painting" if m_type == "painting" else "V&A Museum",
                "confidence": 0.96,
            })
    except Exception:
        pass
    return results[:limit]


def fetch_met_museum(query: str, required_phrases: list[str], paintings_only: bool = False, limit: int = 5) -> list[dict]:
    """The Metropolitan Museum of Art (New York) - free CC0 Open Access collection."""
    results = []
    try:
        search_params = {"q": query, "hasImages": "true"}
        if paintings_only:
            search_params["medium"] = "Paintings|Drawings|Prints"

        search_resp = requests.get(MET_SEARCH_URL, params=search_params, headers=HEADERS, timeout=10).json()
        object_ids = (search_resp.get("objectIDs") or [])[:12]

        for oid in object_ids:
            if len(results) >= limit:
                break
            obj = requests.get(f"{MET_OBJECT_URL}/{oid}", headers=HEADERS, timeout=8).json()
            image_url = obj.get("primaryImageSmall") or obj.get("primaryImage")
            if not image_url:
                continue

            title_clean = clean_html(obj.get("title") or query)[:200]
            desc_parts = [obj.get("classification", ""), obj.get("medium", ""), obj.get("culture", ""), obj.get("objectDate", "")]
            desc_clean = clean_html(" | ".join([p for p in desc_parts if p]))[:500]

            if not is_valid_museum_item(title_clean, desc_clean, required_phrases, paintings_only):
                continue

            year = obj.get("objectBeginDate") or extract_year(str(obj.get("objectDate", "")))
            m_type = "painting" if paintings_only else detect_media_type(title_clean, desc_clean, year)
            results.append({
                "source": "met_museum",
                "source_id": str(oid),
                "title": title_clean,
                "description": desc_clean,
                "media_type": m_type,
                "year_start": year if isinstance(year, int) else None,
                "year_end": year if isinstance(year, int) else None,
                "image_url": image_url,
                "thumb_url": obj.get("primaryImageSmall") or image_url,
                "license": "CC0 Public Domain",
                "attribution": clean_html(obj.get("artistDisplayName") or "The Metropolitan Museum of Art")[:150],
                "source_url": obj.get("objectURL", "https://www.metmuseum.org/art/collection"),
                "badge": "The Met Painting" if m_type == "painting" else "The Met Museum",
                "confidence": 0.96,
            })
    except Exception:
        pass
    return results[:limit]


def fetch_harvard(query: str, required_phrases: list[str], paintings_only: bool = False, limit: int = 6) -> list[dict]:
    """Harvard Art Museums - Paintings, Drawings, Prints & Historical Photographs."""
    api_key = os.environ.get("HARVARD_API_KEY")
    if not api_key:
        return []
    results = []
    try:
        classification = "Paintings|Drawings|Prints" if paintings_only else "Paintings|Drawings|Prints|Photographs"
        resp = requests.get(
            HARVARD_URL,
            params={
                "apikey": api_key,
                "keyword": f'"{query}"',
                "classification": classification,
                "hasimage": 1,
                "permission": 0,
                "size": limit + 5,
            },
            timeout=10,
        ).json()
        for rec in resp.get("records", []):
            image_url = rec.get("primaryimageurl")
            if not image_url:
                images = rec.get("images") or []
                if images:
                    image_url = images[0].get("baseimageurl")
            if not image_url:
                continue

            title_clean = clean_html(rec.get("title", query))[:200]
            desc_parts = [rec.get("classification", ""), rec.get("medium", ""), rec.get("culture", ""), rec.get("dated", "")]
            desc_clean = clean_html(" | ".join([p for p in desc_parts if p]))[:500]

            if not is_valid_museum_item(title_clean, desc_clean, required_phrases, paintings_only):
                continue

            obj_id = str(rec.get("id") or rec.get("objectnumber") or image_url[-25:])
            people = rec.get("people") or []
            artist = people[0].get("name") if people else "Harvard Art Museums"
            year = extract_year(str(rec.get("dated", "")))
            m_type = "painting" if paintings_only else detect_media_type(title_clean, desc_clean, year)

            results.append({
                "source": "harvard",
                "source_id": obj_id,
                "title": title_clean,
                "description": desc_clean,
                "media_type": m_type,
                "year_start": year,
                "year_end": year,
                "image_url": image_url,
                "thumb_url": f"{image_url}?height=300&width=300",
                "license": rec.get("creditline", "Harvard Art Museums Open Access")[:120],
                "attribution": clean_html(artist)[:150],
                "source_url": rec.get("url", "https://harvardartmuseums.org/collections"),
                "badge": "Harvard Painting" if m_type == "painting" else "Harvard Art Museums",
                "confidence": 0.96,
            })
    except Exception:
        pass
    return results[:limit]


def fetch_smithsonian(query: str, required_phrases: list[str], paintings_only: bool = False, limit: int = 6) -> list[dict]:
    """Smithsonian Open Access (Freer & Sackler Galleries + National Museums)."""
    api_key = os.environ.get("GOV_DATA_") or os.environ.get("SMITHSONIAN_API_KEY")
    if not api_key:
        return []
    results = []
    try:
        q_str = f'"{query}" AND online_media_type:Images'
        if paintings_only:
            q_str += " AND (object_type:Paintings OR object_type:Drawings OR object_type:Prints)"
        resp = requests.get(SI_URL, params={"q": q_str, "rows": limit + 5, "api_key": api_key}, timeout=10).json()
        for row in resp.get("response", {}).get("rows", []):
            content = row.get("content", {})
            desc_non = content.get("descriptiveNonRepeating", {})
            media_list = desc_non.get("online_media", {}).get("media", [])
            if not media_list:
                continue
            image_url = media_list[0].get("content") or media_list[0].get("thumbnail")
            if not image_url:
                continue

            title_clean = clean_html(row.get("title", query))[:200]
            desc_clean = f"Smithsonian {desc_non.get('data_source', 'Open Access Collection')}"[:500]
            if not is_valid_museum_item(title_clean, desc_clean, required_phrases, paintings_only):
                continue

            freetext = content.get("freetext", {})
            date_str = first_item(freetext.get("date", []), {})
            year = extract_year(date_str.get("content", "") if isinstance(date_str, dict) else "")
            m_type = "painting" if paintings_only else detect_media_type(title_clean, desc_clean, year)
            results.append({
                "source": "smithsonian",
                "source_id": row.get("id", image_url[-25:]),
                "title": title_clean,
                "description": desc_clean,
                "media_type": m_type,
                "year_start": year,
                "year_end": year,
                "image_url": image_url,
                "thumb_url": media_list[0].get("thumbnail") or image_url,
                "license": "CC0 Public Domain",
                "attribution": desc_non.get("data_source", "Smithsonian Institution")[:150],
                "source_url": desc_non.get("record_link", "https://www.si.edu/openaccess"),
                "badge": "Smithsonian Painting" if m_type == "painting" else "Smithsonian CC0",
                "confidence": 0.95,
            })
    except Exception:
        pass
    return results[:limit]


def fetch_europeana(query: str, required_phrases: list[str], paintings_only: bool = False, limit: int = 6) -> list[dict]:
    """Europeana (British Library & European National Galleries)."""
    api_key = os.environ.get("EUROPEANA_API_KEY")
    if not api_key:
        return []
    results = []
    try:
        params = {
            "wskey": api_key,
            "query": f'"{query}"',
            "qf": ["TYPE:IMAGE"],
            "media": "true",
            "rows": limit + 5,
        }
        if paintings_only:
            params["qf"].append("WHAT:painting OR WHAT:drawing OR WHAT:engraving OR WHAT:print")

        resp = requests.get(EUROPEANA_URL, params=params, timeout=10).json()
        for item in resp.get("items", []):
            full_url = first_item(item.get("edmIsShownBy"), "")
            preview_url = first_item(item.get("edmPreview"), "")
            image_url = full_url if full_url.lower().endswith((".jpg", ".jpeg", ".png", ".webp")) else preview_url
            if not image_url:
                continue

            title_clean = clean_html(str(first_item(item.get("title"), query)))[:200]
            desc_clean = clean_html(str(first_item(item.get("dcDescription"), "")))[:500]
            if not is_valid_museum_item(title_clean, desc_clean, required_phrases, paintings_only):
                continue

            provider = first_item(item.get("dataProvider"), "Europeana")
            year = extract_year(str(first_item(item.get("year"), "")))
            m_type = "painting" if paintings_only else detect_media_type(title_clean, desc_clean, year)
            results.append({
                "source": "europeana",
                "source_id": item.get("id", ""),
                "title": title_clean,
                "description": desc_clean,
                "media_type": m_type,
                "year_start": year,
                "year_end": year,
                "image_url": image_url,
                "thumb_url": preview_url or image_url,
                "license": str(first_item(item.get("rights"), "Public Domain")),
                "attribution": str(provider)[:150],
                "source_url": item.get("guid", ""),
                "badge": "British Library" if "british library" in provider.lower() else ("Europeana Painting" if m_type == "painting" else "Europeana Archive"),
                "confidence": 0.95,
            })
    except Exception:
        pass
    return results[:limit]


def fetch_loc(query: str, required_phrases: list[str], limit: int = 6) -> list[dict]:
    """Library of Congress Prints & Photographs Division."""
    results = []
    try:
        resp = requests.get(
            LOC_URL,
            params={"q": f'"{query}"', "fo": "json", "c": limit + 5},
            headers=HEADERS,
            timeout=10,
        ).json()
        for item in resp.get("results", []):
            img_obj = item.get("image", {})
            full_url = img_obj.get("full") or img_obj.get("thumb") or ""
            thumb_url = img_obj.get("thumb") or full_url
            if not full_url:
                continue
            if full_url.startswith("//"):
                full_url = "https:" + full_url
            if thumb_url.startswith("//"):
                thumb_url = "https:" + thumb_url

            title_clean = clean_html(item.get("title", query))[:200]
            desc_clean = clean_html(item.get("medium") or item.get("notes") or "")[:500]
            if not is_valid_museum_item(title_clean, desc_clean, required_phrases):
                continue

            pk = str(item.get("pk") or item.get("id") or full_url[-30:])
            year = extract_year(str(item.get("created_published_date", "")))
            m_type = detect_media_type(title_clean, desc_clean, year)
            results.append({
                "source": "loc",
                "source_id": pk,
                "title": title_clean,
                "description": desc_clean,
                "media_type": m_type,
                "year_start": year,
                "year_end": year,
                "image_url": full_url,
                "thumb_url": thumb_url,
                "license": "No known restrictions on publication",
                "attribution": "Library of Congress Prints & Photographs",
                "source_url": item.get("links", {}).get("item", "https://www.loc.gov/pictures/"),
                "badge": "Library of Congress",
                "confidence": 0.94,
            })
    except Exception:
        pass
    return results[:limit]


# ==========================================
# CLEAN 3-TIER CURATED MUSEUM PIPELINE
# ==========================================
def fetch_curated_museum_media(raw_landmark_name: str, region_hint: Optional[str] = None) -> tuple[list[dict], str]:
    canonical, _ = normalize_landmark_name(raw_landmark_name)
    aliases = generate_search_aliases(raw_landmark_name)

    all_items = []
    seen = set()

    def _add(items: list[dict], override_badge: str = None, is_regional: bool = False):
        for it in items:
            key = (it["source"], it["source_id"])
            if key in seen:
                continue
            seen.add(key)
            if override_badge:
                it["badge"] = override_badge
            if is_regional:
                it["description"] = f"[Regional Museum Record] {it['description']}"[:500]
                it["confidence"] = 0.72
            all_items.append(it)

    # TIER 1: Exact Landmark Name across all 6 Curated Museums (Paintings prioritized first)
    with ThreadPoolExecutor(max_workers=6) as pool:
        t1_futures = [
            pool.submit(fetch_vam, canonical, aliases, True, 4),
            pool.submit(fetch_vam, canonical, aliases, False, 4),
            pool.submit(fetch_met_museum, canonical, aliases, False, 4),
            pool.submit(fetch_harvard, canonical, aliases, False, 4),
            pool.submit(fetch_smithsonian, canonical, aliases, False, 4),
            pool.submit(fetch_europeana, canonical, aliases, False, 4),
            pool.submit(fetch_loc, canonical, aliases, 4),
        ]
        for fut in t1_futures:
            _add(fut.result())

    if len(all_items) >= 3:
        return all_items, "Verified museum & national library records loaded."

    # TIER 2: Historical / Colonial Aliases across the 6 Museums
    for alias in aliases[1:3]:
        with ThreadPoolExecutor(max_workers=5) as pool:
            t2_futures = [
                pool.submit(fetch_vam, alias, aliases, False, 3),
                pool.submit(fetch_met_museum, alias, aliases, False, 3),
                pool.submit(fetch_harvard, alias, aliases, False, 3),
                pool.submit(fetch_smithsonian, alias, aliases, False, 3),
                pool.submit(fetch_europeana, alias, aliases, False, 3),
            ]
            for fut in t2_futures:
                _add(fut.result())

    if len(all_items) >= 2:
        return all_items, "Historical & colonial museum records loaded."

    # TIER 3: Curated Regional Museum Fallback (e.g. 'Lahore', 'Hunza', 'Paris', 'Rome')
    region_query = region_hint or REGIONAL_FALLBACKS.get(canonical)
    if not region_query and "," in raw_landmark_name:
        region_query = raw_landmark_name.split(",")[-1].strip()

    if region_query:
        reg_phrases = [region_query] + aliases
        with ThreadPoolExecutor(max_workers=5) as pool:
            t3_futures = [
                pool.submit(fetch_vam, region_query, reg_phrases, True, 3),
                pool.submit(fetch_met_museum, region_query, reg_phrases, True, 3),
                pool.submit(fetch_harvard, region_query, reg_phrases, True, 3),
                pool.submit(fetch_smithsonian, region_query, reg_phrases, True, 3),
                pool.submit(fetch_europeana, region_query, reg_phrases, True, 3),
            ]
            for fut in t3_futures:
                _add(fut.result(), override_badge="Estimated (Amber)", is_regional=True)

    if all_items:
        return all_items, f"No exact monument records found — showing curated museum artworks from {region_query}."

    return [], "No curated museum images found for this landmark yet — showing historical summary and 3D map."


# ==========================================
# CRASH-PROOF WIKIPEDIA TEXT INGESTION (FOR RAG ONLY)
# ==========================================
def fetch_and_chunk_wikipedia_text(raw_landmark_name: str, chunk_size: int = 800, overlap: int = 150) -> tuple[str, str, list[dict]]:
    """
    Fetches ONLY historical text for the /ask RAG chatbot (zero images).
    Handles DisambiguationError and PageError cleanly without crashing.
    """
    aliases = generate_search_aliases(raw_landmark_name)
    page = None

    for candidate in aliases:
        try:
            page = wikipedia.page(candidate, auto_suggest=False)
            break
        except wikipedia.exceptions.DisambiguationError as e:
            for option in e.options[:3]:
                try:
                    page = wikipedia.page(option, auto_suggest=False)
                    break
                except Exception:
                    continue
            if page:
                break
        except Exception:
            # Fallback to search query if exact title misses
            try:
                hits = wikipedia.search(candidate, results=2)
                for h in hits:
                    try:
                        page = wikipedia.page(h, auto_suggest=False)
                        break
                    except Exception:
                        continue
                if page:
                    break
            except Exception:
                continue

    if not page:
        canonical, _ = normalize_landmark_name(raw_landmark_name)
        return (
            f"Historical overview for {canonical}.",
            "https://en.wikipedia.org",
            [],
        )

    summary = clean_html(page.summary)[:600]
    source_url = page.url
    full_text = page.content

    chunks = []
    start = 0
    while start < len(full_text):
        end = start + chunk_size
        chunk_text = full_text[start:end].strip()
        if len(chunk_text) > 100:
            chunks.append({
                "source_url": source_url,
                "text": chunk_text,
                "year_hint": extract_year(chunk_text),
            })
        start += (chunk_size - overlap)

    return summary, source_url, chunks[:20]


def get_or_ingest_landmark(
    raw_name: str,
    lat: float,
    lon: float,
    wikidata_id: Optional[str] = None,
    region_hint: Optional[str] = None,
    force_refresh: bool = False,
) -> tuple[dict, str]:
    canonical, _ = normalize_landmark_name(raw_name)

    existing = (
        supabase_client.table("landmarks")
        .select("*")
        .ilike("name", canonical)
        .limit(1)
        .execute()
        .data
    )
    if existing and not force_refresh:
        return existing[0], "Loaded from ChronoScape museum cache."

    if existing and force_refresh:
        landmark = existing[0]
        landmark_id = landmark["id"]
        supabase_client.table("media").delete().eq("landmark_id", landmark_id).execute()
    else:
        summary, _, chunks = fetch_and_chunk_wikipedia_text(raw_name)
        insert_payload = {
            "name": canonical,
            "lat": lat,
            "lon": lon,
            "summary": summary,
        }
        if wikidata_id:
            insert_payload["wikidata_id"] = wikidata_id

        lm_res = supabase_client.table("landmarks").insert(insert_payload).execute()
        landmark = lm_res.data[0]
        landmark_id = landmark["id"]

        if chunks:
            chunk_vecs = get_embeddings_batch([c["text"] for c in chunks])
            chunk_rows = [
                {
                    "landmark_id": landmark_id,
                    "source_url": c["source_url"],
                    "text": c["text"],
                    "year_hint": c["year_hint"],
                    "embedding": vec,
                }
                for c, vec in zip(chunks, chunk_vecs)
            ]
            supabase_client.table("knowledge_chunks").insert(chunk_rows).execute()

    imgs, notice_msg = fetch_curated_museum_media(raw_name, region_hint=region_hint)
    if imgs:
        media_vecs = get_embeddings_batch([f"{i['title']} - {i['description']}".strip() for i in imgs])
        for img, vec in zip(imgs, media_vecs):
            img["landmark_id"] = landmark_id
            img["embedding"] = vec
        supabase_client.table("media").insert(imgs).execute()

    return landmark, notice_msg


# ==========================================
# API ENDPOINTS
# ==========================================
@app.get("/health")
def health():
    return {"status": "ok", "version": "3.0.0"}


@app.post("/explore")
def explore_landmark(req: ExploreRequest):
    landmark, notice = get_or_ingest_landmark(
        req.name,
        req.lat,
        req.lon,
        wikidata_id=req.wikidata_id,
        region_hint=req.region_hint,
        force_refresh=bool(req.force_refresh),
    )
    query = (
        supabase_client.table("media")
        .select("id, source, media_type, title, description, year_start, image_url, thumb_url, license, attribution, source_url, badge, confidence")
        .eq("landmark_id", landmark["id"])
    )
    if req.media_filter == "paintings":
        query = query.eq("media_type", "painting")
    elif req.media_filter == "photos":
        query = query.eq("media_type", "image")

    media = query.order("confidence", desc=True).execute().data

    if not media:
        notice = "No curated museum images found for this landmark yet — showing historical summary and 3D map."
    elif any(m.get("badge") == "Estimated (Amber)" for m in media):
        notice = "No exact monument records found — showing curated regional museum artworks."

    return {
        "landmark": landmark,
        "media": media,
        "aliases_used": generate_search_aliases(req.name),
        "notice": notice,
    }


@app.post("/ask")
def ask_the_past(req: AskRequest):
    landmark, _ = get_or_ingest_landmark(req.landmark_name, req.lat, req.lon)
    landmark_id = landmark["id"]
    aliases = generate_search_aliases(req.landmark_name)

    normalized_q = f"{landmark_id}:{req.question.strip().lower()}:{req.era_filter or 'all'}"
    q_hash = hashlib.sha256(normalized_q.encode("utf-8")).hexdigest()

    try:
        cached = (
            supabase_client.table("answer_cache")
            .select("answer, citations")
            .eq("question_hash", q_hash)
            .limit(1)
            .execute()
            .data
        )
        if cached:
            return {
                "landmark_id": landmark_id,
                "landmark_name": landmark["name"],
                "answer": cached[0]["answer"],
                "citations": cached[0].get("citations", []),
                "cached": True,
            }
    except Exception:
        pass

    enriched_query = f"{req.question} ({', '.join(aliases[:3])})"
    q_embedding = get_embeddings_batch([enriched_query])[0]
    rpc_res = supabase_client.rpc(
        "match_knowledge_chunks",
        {
            "query_embedding": q_embedding,
            "match_count": 5,
            "filter_landmark_id": landmark_id,
        },
    ).execute()

    chunks = rpc_res.data or []
    if not chunks:
        return {
            "landmark_id": landmark_id,
            "landmark_name": landmark["name"],
            "answer": f"I don't have enough verified archival text on {landmark['name']} to answer that specifically yet.",
            "citations": [],
            "cached": False,
        }

    context_blocks = []
    citations = []
    for idx, ch in enumerate(chunks, start=1):
        context_blocks.append(f"[Source {idx}] {ch['text']}")
        url = ch.get("source_url")
        if url and url not in citations:
            citations.append(url)

    system_prompt = (
        "You are Time-Lens, an archival historian AI inside ChronoScape 3D. "
        "Answer the user's question concisely and vividly using ONLY the provided archival sources. "
        "Note that historical sources may refer to the landmark or region using colonial or local aliases listed below. "
        "Do not invent dates, builders, or events not supported by the context. "
        "Cite sources inline like [Source 1] when stating specific historical facts."
    )
    user_prompt = (
        f"Landmark: {landmark['name']}\n"
        f"Known Historical / Colonial Aliases: {', '.join(aliases)}\n"
        f"Era Focus: {req.era_filter or 'All Eras'}\n"
        f"Question: {req.question}\n\n"
        f"Archival Context:\n" + "\n\n".join(context_blocks)
    )

    gen_response = genai_client.models.generate_content(
        model="gemini-2.5-flash",
        contents=user_prompt,
        config=types.GenerateContentConfig(
            system_instruction=system_prompt,
            temperature=0.2,
        ),
    )
    answer_text = gen_response.text.strip()

    try:
        supabase_client.table("answer_cache").insert({
            "landmark_id": landmark_id,
            "question_hash": q_hash,
            "question": req.question.strip(),
            "answer": answer_text,
            "citations": citations,
        }).execute()
    except Exception:
        pass

    return {
        "landmark_id": landmark_id,
        "landmark_name": landmark["name"],
        "answer": answer_text,
        "citations": citations,
        "cached": False,
    }


@app.get("/image-proxy")
def proxy_image(url: str = Query(..., description="Museum image URL to proxy")):
    allowed_prefixes = (
        "https://framemark.vam.ac.uk/",
        "https://images.metmuseum.org/",
        "https://nrs.harvard.edu/",
        "https://ids.lib.harvard.edu/",
        "https://ids.si.edu/",
        "https://tile.loc.gov/",
        "https://api.europeana.eu/",
    )
    if not url.startswith(allowed_prefixes):
        raise HTTPException(status_code=400, detail="Unsupported museum domain for proxy.")
    try:
        resp = requests.get(url, headers=HEADERS, timeout=15)
        resp.raise_for_status()
        content_type = resp.headers.get("Content-Type", "image/jpeg")
        return Response(
            content=resp.content,
            media_type=content_type,
            headers={"Cache-Control": "public, max-age=86400"},
        )
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Image proxy failed: {e}")