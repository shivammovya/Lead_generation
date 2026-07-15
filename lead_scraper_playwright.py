#lead_scraper_playwright.py
from lead_scraper import export_leads_to_excel, search_leads, NoPolygonForAreaError, AreaNotFoundError


def main():
    category = input("Category [hospital]: ").strip() or "hospital"
    keyword = input(
        "Keyword/specialty (optional; leave blank for all hospitals) []: "
    ).strip()
    area = input("Area [Nikol]: ").strip() or "Nikol"
    city = input("City [Ahmedabad]: ").strip() or "Ahmedabad"
    state = input("State [Gujarat]: ").strip() or "Gujarat"
    country = input("Country [India]: ").strip() or "India"
    target_count_text = input("How many leads? [50]: ").strip()
    target_count = int(target_count_text) if target_count_text else 50

    try:
        leads = search_leads(
            category=category,
            keyword=keyword,
            area=area,
            city=city,
            state=state,
            country=country,
            target_count=target_count,
        )
    except NoPolygonForAreaError as e:
        print(f"\nERROR: {e}")
        return
    except AreaNotFoundError as e:
        print(f"\nERROR: {e}")
        return

    print(f"\nFound {len(leads)} leads strictly inside '{area}':\n")
    for lead in leads:
        print(
            f"  {lead['title']} | {lead['_distance_from_centroid_km']}km | "
            f"{lead['phone'] or 'no phone'} | {lead['website'] or 'no website'} | "
            f"{lead['address']}"
        )

    excel_file = export_leads_to_excel(leads, category, keyword, area, city)
    print(f"\nExcel file created: {excel_file.resolve()}")


if __name__ == "__main__":
    main()
