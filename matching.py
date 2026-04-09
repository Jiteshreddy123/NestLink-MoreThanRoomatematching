from sklearn.metrics.pairwise import cosine_similarity


def normalize_city(city: str) -> str:
    return " ".join((city or "").strip().split())


def budget_rel_diff(a: float, b: float) -> float:
    a, b = float(a), float(b)
    m = max(abs(a), abs(b), 1.0)
    return abs(a - b) / m


def budget_fit_label(rel_diff: float, max_diff: float) -> str:
    if rel_diff <= max_diff * 0.4:
        return "Strong budget fit"
    if rel_diff <= max_diff:
        return "Compatible budget"
    return "Stretch budget fit"


def profile_completion(profile: dict) -> int:
    keys = [
        "age",
        "city",
        "budget",
        "sleep_time",
        "cleanliness",
        "profession",
        "work_mode",
        "smoking",
        "pets",
        "food_preference",
        "noise_tolerance",
        "move_in_month",
        "govt_id_number",
        "parent_name",
        "parent_phone",
    ]
    filled = 0
    for key in keys:
        value = profile.get(key)
        if value not in (None, "", 0):
            filled += 1
    return int(round((filled / len(keys)) * 100))


def _norm_budget(value):
    return min(max(float(value or 0), 0.0), 50000.0) / 50000.0


def _norm_age(value):
    return min(max(float(value or 18), 18.0), 80.0) / 80.0


def _encode_sleep(val):
    return 0.0 if val == "Early sleeper" else 1.0


def _encode_clean(val):
    mapping = {"Messy": 0.0, "Average": 1.0, "Very Clean": 2.0}
    return mapping.get(val, 1.0)


def _encode_binary_preference(val):
    mapping = {"No": 0.0, "Sometimes": 0.5, "Yes": 1.0}
    return mapping.get(val, 0.5)


def _encode_food(val):
    mapping = {"Vegetarian": 0.0, "Eggetarian": 0.5, "Non-vegetarian": 1.0}
    return mapping.get(val, 0.5)


def _encode_work(val):
    mapping = {"Student": 0.0, "Remote": 0.33, "Hybrid": 0.66, "On-site": 1.0}
    return mapping.get(val, 0.5)


def _encode_noise(val):
    mapping = {"Quiet": 0.0, "Balanced": 0.5, "Social": 1.0}
    return mapping.get(val, 0.5)


def build_match_vector(profile: dict):
    return [[
        _norm_age(profile.get("age")),
        _norm_budget(profile.get("budget")),
        _encode_sleep(profile.get("sleep_time")),
        _encode_clean(profile.get("cleanliness")) / 2.0,
        _encode_work(profile.get("work_mode")),
        _encode_binary_preference(profile.get("smoking")),
        _encode_binary_preference(profile.get("pets")),
        _encode_food(profile.get("food_preference")),
        _encode_noise(profile.get("noise_tolerance")),
    ]]


def cosine_similarity_score(profile_a: dict, profile_b: dict) -> float:
    return float(cosine_similarity(build_match_vector(profile_a), build_match_vector(profile_b))[0][0])


def _shared_traits(me: dict, other: dict):
    reasons = []
    if me.get("sleep_time") and me.get("sleep_time") == other.get("sleep_time"):
        reasons.append(f"same sleep routine ({me['sleep_time'].lower()})")
    if me.get("cleanliness") and me.get("cleanliness") == other.get("cleanliness"):
        reasons.append(f"same cleanliness style ({me['cleanliness'].lower()})")
    if me.get("work_mode") and me.get("work_mode") == other.get("work_mode"):
        reasons.append(f"similar weekday rhythm ({me['work_mode'].lower()})")
    if me.get("food_preference") and me.get("food_preference") == other.get("food_preference"):
        reasons.append(f"same food preference ({me['food_preference'].lower()})")
    if me.get("noise_tolerance") and me.get("noise_tolerance") == other.get("noise_tolerance"):
        reasons.append(f"same home vibe ({me['noise_tolerance'].lower()})")
    return reasons


def rank_matches(current_profile: dict, candidate_profiles: list[dict], max_budget_diff: float, top_n: int):
    current_vector = build_match_vector(current_profile)
    my_budget = float(current_profile.get("budget") or 0)
    ranked = []

    for candidate in candidate_profiles:
        rel_diff = budget_rel_diff(my_budget, float(candidate.get("budget") or 0))
        if rel_diff > max_budget_diff:
            continue

        candidate_vector = build_match_vector(candidate)
        cosine = cosine_similarity(current_vector, candidate_vector)[0][0]

        lifestyle_bonus = 0.0
        if current_profile.get("sleep_time") == candidate.get("sleep_time"):
            lifestyle_bonus += 0.05
        if current_profile.get("cleanliness") == candidate.get("cleanliness"):
            lifestyle_bonus += 0.06
        if current_profile.get("work_mode") and current_profile.get("work_mode") == candidate.get("work_mode"):
            lifestyle_bonus += 0.04
        if current_profile.get("smoking") and current_profile.get("smoking") == candidate.get("smoking"):
            lifestyle_bonus += 0.04
        if current_profile.get("pets") and current_profile.get("pets") == candidate.get("pets"):
            lifestyle_bonus += 0.03

        budget_penalty = min(rel_diff / max_budget_diff, 1.0) * 0.12 if max_budget_diff else 0.0
        score = max(0, min(100, int(round((cosine + lifestyle_bonus - budget_penalty) * 100))))

        reasons = _shared_traits(current_profile, candidate)
        if rel_diff <= max_budget_diff * 0.4:
            reasons.insert(0, "budgets are closely aligned")
        elif rel_diff <= max_budget_diff:
            reasons.insert(0, "budgets are still within range")

        ranked.append(
            {
                **candidate,
                "score": score,
                "budget_fit": budget_fit_label(rel_diff, max_budget_diff),
                "why": reasons[:3],
            }
        )

    ranked.sort(key=lambda row: (-row["score"], row.get("name", "").lower()))
    return ranked[:top_n]
