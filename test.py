from hh import HH

hh = HH.from_auth_dir()

for vacancy_id in hh.get_vacancy_ids()[:10]:
    description = hh.get_vacancy_description(vacancy_id)
    print(f"--- https://hh.ru/vacancy/{vacancy_id}")
    print(description[:300], "\n")
