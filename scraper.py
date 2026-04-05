import requests
from bs4 import BeautifulSoup
import csv
import time

BASE_URL = "https://www.hubspot.com/agencies"

HEADERS = {
    "User-Agent": "Mozilla/5.0"
}

def get_page(page):
    params = {
        "country": "AUSTRALIA",
        "page": page
    }
    response = requests.get(BASE_URL, headers=HEADERS, params=params)
    return response.text

def parse_agencies(html):
    soup = BeautifulSoup(html, "html.parser")
    agencies = []

    # NOTE: These selectors may need adjustment if HubSpot changes layout
    cards = soup.find_all("div", class_="agency-card")

    for card in cards:
        try:
            name = card.find("h3").get_text(strip=True)

            website_tag = card.find("a", href=True)
            website = website_tag["href"] if website_tag else ""

            tier_tag = card.find("span", class_="tier")
            tier = tier_tag.get_text(strip=True) if tier_tag else ""

            location_tag = card.find("div", class_="location")
            location = location_tag.get_text(strip=True) if location_tag else "Australia"

            agencies.append({
                "Agency Name": name,
                "Website": website,
                "HubSpot Tier": tier,
                "Location": location
            })

        except Exception as e:
            print("Error parsing card:", e)

    return agencies

def save_to_csv(data, filename="hubspot_agencies_au.csv"):
    keys = ["Agency Name", "Website", "HubSpot Tier", "Location"]

    with open(filename, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=keys)
        writer.writeheader()
        writer.writerows(data)

def main():
    all_agencies = []
    page = 1

    while True:
        print(f"Scraping page {page}...")
        html = get_page(page)

        agencies = parse_agencies(html)

        if not agencies:
            print("No more data found. Stopping.")
            break

        all_agencies.extend(agencies)

        page += 1
        time.sleep(2)  # be polite

    print(f"Total agencies collected: {len(all_agencies)}")
    save_to_csv(all_agencies)

if __name__ == "__main__":
    main()
  
