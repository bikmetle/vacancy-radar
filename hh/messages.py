"""The texts the bot sends to Telegram (plain text, no markup)."""

TELEGRAM_TEXT_LIMIT = 4096


def _money(v):
    if v.salary_from is None and v.salary_to is None:
        return "salary not specified"
    low, high = v.salary_from, v.salary_to
    amount = f"{low:,} - {high:,}" if low and high and low != high else f"{(low or high):,}"
    return " ".join(x for x in (amount.replace(",", " "), v.salary_currency, "gross" if v.salary_gross else None) if x)


def _facts(v):
    """Title, company, pay and date of a vacancy, one per line."""
    facts = [
        v.title or f"Vacancy {v.id}",
        " · ".join(x for x in (v.employer_name, v.area) if x),
        " · ".join(x for x in (_money(v), ", ".join(v.work_formats or []).lower()) if x),
        f"published {v.published_at:%Y-%m-%d}" if v.published_at else "",
    ]
    return "\n".join(x for x in facts if x)


def format_contacts(contacts):
    """The 'company contacts' block; '' when contact search is off (None)."""
    if contacts is None:
        return ""
    lines = contacts.lines()
    return "Company contacts:\n" + "\n".join(lines) if lines else "Company contacts: nothing found online"


def format_cover_letter(letter):
    """The 'cover letter' block from (russian, english); '' when there is none."""
    if not letter:
        return ""
    ru, en = letter
    return f"Сопроводительное письмо (RU):\n{ru}\n\nCover letter (EN):\n{en}"


def _score(v, label="match"):
    return f"{v.match_score}/100" if v.match_score is not None else label


def _message(blocks, letter=None):
    """Join the non-empty blocks into one Telegram message.

    `letter` is a (russian, english) cover letter. It goes last and is dropped when the text would not
    fit into one message.
    """
    text = "\n\n".join(b for b in blocks if b)[:TELEGRAM_TEXT_LIMIT]
    letter_text = format_cover_letter(letter)
    if letter_text and len(text) + 2 + len(letter_text) <= TELEGRAM_TEXT_LIMIT:
        text += "\n\n" + letter_text
    return text


def format_match(v, contacts=None, letter=None):
    """Telegram text (plain, no markup) for a vacancy that matches the CV.

    `contacts` (hh.contacts.Contacts) adds what was found on the internet about the company;
    `letter` is a (russian, english) cover letter (see `_message`).
    """
    verdict = f"{_score(v)}: {v.match_reason or ''}".strip()
    apply_url = (v.contacts or {}).get("apply_url")
    apply = f"Apply: {apply_url}" if apply_url and apply_url != v.url else ""
    return _message([_facts(v), verdict, format_contacts(contacts), apply, v.url], letter)


POST_EXCERPT = 700  # characters of the original Telegram post shown in a message


def format_post_contacts(v):
    """Ways to reach the poster, from the post itself and the sender; '' when there are none."""
    found = v.contacts or {}
    items = list(found.get("handles", []))
    if v.sender and v.sender not in items:
        items.insert(0, v.sender)
    items += found.get("emails", []) + found.get("phones", []) + found.get("links", [])
    return "Contacts in the post: " + ", ".join(items) if items else ""


def format_tg_match(v, contacts=None, letter=None):
    """Telegram text for a matching vacancy found in a Telegram group (see `format_match`)."""
    excerpt = (v.text or "").strip()
    if len(excerpt) > POST_EXCERPT:
        excerpt = excerpt[:POST_EXCERPT].rstrip() + "..."
    head = "\n".join(x for x in (v.title or "Vacancy from Telegram", v.employer_name or "",
                                 f"in {v.chat_title}" if v.chat_title else "") if x)
    verdict = f"{_score(v)}: {v.match_reason or ''}".strip()
    return _message([head, verdict, excerpt, format_post_contacts(v), format_contacts(contacts), v.url or ""],
                    letter)


def format_rejected(v):
    """Telegram text for a vacancy the LLM judged not matching the CV, with its reason."""
    score = f"not matching, {v.match_score}/100" if v.match_score is not None else "not matching"
    return _message([_facts(v), f"{score}: {v.match_reason or 'no reason recorded'}", v.url])


def format_groups(groups):
    lines = []
    for g in groups:
        state = "" if g.enabled else " (disabled)"
        when = f"last read {g.last_scanned_at:%Y-%m-%d %H:%M} UTC" if g.last_scanned_at else "not read yet"
        lines.append(f"{g.title or g.username or g.chat_id}{state}\n  id {g.chat_id}, {when}")
    return "\n".join(lines)


def format_candidates(found):
    return "\n".join(f"{g.title}: {g.chat_id}" + (f" (@{g.username})" if g.username else "") for g in found)
