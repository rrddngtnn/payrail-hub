"""Locale-aware autofill identity for payment checkout forms.

Generates plausible per-country billing profiles (name, address, phone) for
payment rails that require them (UPI, iDEAL, Pix, GoPay, MoMo, ...).
Profiles are deterministic per (country, seed) so a job can be resumed with
the same identity, and randomized per job when no seed is given.

No external service is contacted: everything is generated locally from
bundled name/geo tables. Override any field via environment variables
(e.g. UPI_BILLING_NAME) — explicit env config always wins.
"""
from __future__ import annotations

import os
import random
from dataclasses import dataclass, asdict


@dataclass(frozen=True)
class BillingIdentity:
    name: str
    line1: str
    city: str
    state: str
    postal: str
    country: str  # ISO 3166-1 alpha-2
    phone: str = ""
    tax_id: str = ""

    def as_dict(self) -> dict:
        return asdict(self)


def _generate_br_cpf(rng: random.Random) -> str:
    """Generate a structurally valid 11-digit Brazilian CPF (mod-11 check digits)."""
    while True:
        digits = [rng.randint(0, 9) for _ in range(9)]
        if len(set(digits)) > 1:
            break
    s1 = sum(d * w for d, w in zip(digits, range(10, 1, -1)))
    r1 = (s1 * 10) % 11
    d1 = 0 if r1 >= 10 else r1
    digits.append(d1)
    s2 = sum(d * w for d, w in zip(digits, range(11, 1, -1)))
    r2 = (s2 * 10) % 11
    d2 = 0 if r2 >= 10 else r2
    digits.append(d2)
    return "".join(str(d) for d in digits)


# First/last name pools per locale. Keep pools modest but plausible.
_NAMES = {
    "IN": {
        "first": ["Aarav", "Vivaan", "Aditya", "Ishaan", "Kabir", "Rohan", "Arjun", "Raj", "Vikram", "Ananya", "Priya", "Sneha", "Kavya"],
        "last": ["Sharma", "Patel", "Kumar", "Singh", "Gupta", "Mehta", "Iyer", "Nair", "Reddy", "Joshi"],
    },
    "ID": {
        "first": ["Budi", "Agus", "Dewi", "Siti", "Rizky", "Putra", "Andi", "Fitri", "Rina", "Joko"],
        "last": ["Santoso", "Wijaya", "Kusuma", "Hartono", "Pratama", "Saputra", "Hidayat", "Nugroho"],
    },
    "NL": {
        "first": ["Daan", "Sanne", "Lars", "Emma", "Joris", "Anouk", "Bram", "Fleur", "Niels", "Marieke"],
        "last": ["de Vries", "Jansen", "Bakker", "Visser", "Smit", "Mulder", "Bos", "Vos", "Peters"],
    },
    "BR": {
        "first": ["João", "Lucas", "Mateus", "Beatriz", "Carla", "Felipe", "Gabriel", "Marina", "Paulo"],
        "last": ["Silva", "Santos", "Oliveira", "Souza", "Costa", "Pereira", "Almeida", "Ferreira"],
    },
    "VN": {
        "first": ["Nam", "Linh", "Hieu", "Mai", "Tuan", "Hanh", "Long", "Thao", "Quang"],
        "last": ["Nguyen", "Tran", "Le", "Pham", "Hoang", "Vu", "Dang", "Bui"],
    },
    "PH": {
        "first": ["Jose", "Maria", "Juan", "Andrea", "Miguel", "Angel", "Katrina", "Paulo"],
        "last": ["Santos", "Reyes", "Cruz", "Bautista", "Ocampo", "Garcia", "Mendoza", "Villanueva"],
    },
    "TH": {
        "first": ["Somchai", "Niran", "Anong", "Malee", "Kanya", "Pranee", "Wichai", "Sri"],
        "last": ["Saetang", "Wong", "Chai", "Srisuk", "Kitti", "Thong", "Phan"],
    },
}

# Street/city/state/postal pools per locale. Postal formats match each
# country's real scheme so tax/zip validation passes when present.
_GEO = {
    "IN": {
        "streets": ["MG Road", "Park Street", "Brigade Road", "Anna Salai", "Linking Road", "Ring Road"],
        "cities": [("Mumbai", "MH", "400001"), ("Bengaluru", "KA", "560001"), ("New Delhi", "DL", "110001"), ("Chennai", "TN", "600001"), ("Kolkata", "WB", "700001"), ("Pune", "MH", "411001")],
        "phone_fmt": "+91-98%08d",
    },
    "ID": {
        "streets": [
            "Jl. Jend. Sudirman",
            "Jl. M.H. Thamrin",
            "Jl. Gatot Subroto",
            "Jl. H.R. Rasuna Said",
            "Jl. Kemang Raya",
            "Jl. Kebon Sirih",
            "Jl. Asia Afrika",
            "Jl. Braga",
            "Jl. Tunjungan",
            "Jl. Darmo",
            "Jl. Malioboro",
            "Jl. Diponegoro",
        ],
        "cities": [
            ("Jakarta", "DKI Jakarta", "12190"),
            ("Jakarta", "DKI Jakarta", "10350"),
            ("Jakarta", "DKI Jakarta", "12710"),
            ("Bandung", "Jawa Barat", "40111"),
            ("Bandung", "Jawa Barat", "40261"),
            ("Surabaya", "Jawa Timur", "60272"),
            ("Surabaya", "Jawa Timur", "60241"),
            ("Yogyakarta", "DI Yogyakarta", "55213"),
            ("Medan", "Sumatera Utara", "20114"),
            ("Semarang", "Jawa Tengah", "50134"),
        ],
        "phone_fmt": "+62-8%09d",
    },
    "NL": {
        "streets": ["Keizersgracht", "Herengracht", "Kalverstraat", "Damstraat", "Prinsengracht", "Nieuwstraat"],
        "cities": [("Amsterdam", "NH", "1012"), ("Rotterdam", "ZH", "3011"), ("Utrecht", "UT", "3511"), ("Den Haag", "ZH", "2511")],
        "phone_fmt": "+31-6%08d",
    },
    "BR": {
        "streets": ["Rua Augusta", "Avenida Paulista", "Rua Oscar Freire", "Avenida Brasil", "Rua da Quitanda"],
        "cities": [("São Paulo", "SP", "01310"), ("Rio de Janeiro", "RJ", "20040"), ("Belo Horizonte", "MG", "30140"), ("Curitiba", "PR", "80010")],
        "phone_fmt": "+55-11-9%08d",
    },
    "VN": {
        "streets": ["Nguyen Hue", "Le Loi", "Tran Hung Dao", "Pham Ngu Lao", "Hai Ba Trung"],
        "cities": [("Ho Chi Minh City", "SG", "700000"), ("Hanoi", "HN", "100000"), ("Da Nang", "DN", "500000")],
        "phone_fmt": "+84-9%09d",
    },
    "PH": {
        "streets": ["Ayala Avenue", "Roxas Boulevard", "Taft Avenue", "Quezon Avenue", "Ortigas Avenue"],
        "cities": [("Manila", "MN", "1000"), ("Cebu City", "CB", "6000"), ("Davao City", "DA", "8000")],
        "phone_fmt": "+63-9%09d",
    },
    "TH": {
        "streets": ["Sukhumvit Road", "Silom Road", "Rama IV Road", "Ploenchit Road", "Wireless Road"],
        "cities": [("Bangkok", "BK", "10110"), ("Chiang Mai", "CM", "50000"), ("Phuket", "PK", "83000")],
        "phone_fmt": "+66-8%09d",
    },
}


_EXTRA_GEO = {
    "KR": {
        "first": ["Minjun", "Seojun", "Jiwon", "Sumin", "Hyunwoo", "Jisoo"],
        "last": ["Kim", "Lee", "Park", "Choi", "Jung", "Kang"],
        "streets": ["Teheran-ro", "Gangnam-daero", "Sejong-daero", "Jong-ro"],
        "cities": [("Seoul", "Seoul", "06236"), ("Busan", "Busan", "48058"), ("Incheon", "Incheon", "21999")],
        "phone_fmt": "+82-10-%08d",
    },
    "PL": {
        "first": ["Jakub", "Kacper", "Zofia", "Maja", "Piotr", "Anna"],
        "last": ["Nowak", "Kowalski", "Wisniewski", "Wojcik", "Kaminski", "Zielinski"],
        "streets": ["Marszalkowska", "Krakowskie Przedmiescie", "Piotrkowska", "Florianska"],
        "cities": [("Warsaw", "MZ", "00-001"), ("Krakow", "MA", "31-001"), ("Gdansk", "PM", "80-001")],
        "phone_fmt": "+48-5%08d",
    },
    "DE": {
        "first": ["Lukas", "Leon", "Hannah", "Mia", "Felix", "Laura"],
        "last": ["Mueller", "Schmidt", "Schneider", "Fischer", "Weber", "Wagner"],
        "streets": ["Friedrichstrasse", "Kurfuerstendamm", "Maximilianstrasse", "Zeil"],
        "cities": [("Berlin", "BE", "10117"), ("Munich", "BY", "80331"), ("Frankfurt", "HE", "60311")],
        "phone_fmt": "+49-17%08d",
    },
    "FR": {
        "first": ["Lucas", "Hugo", "Emma", "Chloe", "Louis", "Camille"],
        "last": ["Martin", "Bernard", "Dubois", "Thomas", "Robert", "Richard"],
        "streets": ["Rue de Rivoli", "Avenue des Champs-Elysees", "Rue de la Republique", "Boulevard Saint-Germain"],
        "cities": [("Paris", "IDF", "75001"), ("Lyon", "ARA", "69001"), ("Marseille", "PAC", "13001")],
        "phone_fmt": "+33-6%08d",
    },
    "SG": {
        "first": ["Wei", "Ryan", "Rachel", "Chloe", "Ethan", "Claire"],
        "last": ["Tan", "Lim", "Lee", "Ng", "Ong", "Wong"],
        "streets": ["Orchard Road", "Marina Boulevard", "Raffles Quay", "Robinson Road"],
        "cities": [("Singapore", "SG", "018989"), ("Singapore", "SG", "238801"), ("Singapore", "SG", "048583")],
        "phone_fmt": "+65-9%07d",
    },
}


def supported_countries() -> list[str]:
    return sorted(_GEO.keys())


def generate_billing_identity(country: str, seed: str | None = None) -> BillingIdentity:
    """Generate a plausible billing identity for a country.

    Deterministic when seed is provided; random otherwise.
    """
    cc = (country or "").upper()
    if cc not in _GEO:
        raise ValueError(f"unsupported country: {country!r} (supported: {', '.join(supported_countries())})")

    rng = random.Random(f"billing:{cc}:{seed}") if seed else random.Random()

    names = _NAMES.get(cc) or _NAMES["IN"]
    geo = _GEO[cc]
    first = rng.choice(names["first"])
    last = rng.choice(names["last"])
    # NL surname convention: "de Vries" capitalizes as-is
    name = f"{first} {last}"
    street_no = rng.randint(1, 999)
    line1 = f"{street_no} {rng.choice(geo['streets'])}"
    city, state, postal = rng.choice(geo["cities"])
    phone = geo["phone_fmt"] % rng.randint(10_000_000, 99_999_999)
    tax_id = _generate_br_cpf(rng) if cc == "BR" else ""

    return BillingIdentity(
        name=name, line1=line1, city=city, state=state,
        postal=postal, country=cc, phone=phone, tax_id=tax_id,
    )


def env_billing_identity(
    country: str,
    env_prefix: str,
    *,
    overrides: dict | None = None,
    seed: str | None = None,
) -> BillingIdentity:
    """Build identity from per-request overrides, env vars, and autofill fallback.

    Precedence: explicit overrides dict > env vars (e.g. UPI_BILLING_NAME) > autofill.
    Works for any ISO country even if not in the built-in autofill table.
    """
    ov = overrides if isinstance(overrides, dict) else {}
    cc = str(ov.get("country") or country or "IN").strip().upper()
    if cc in _GEO:
        autofill = generate_billing_identity(cc, seed=seed)
    elif cc in _EXTRA_GEO:
        rng = random.Random(f"billing:{cc}:{seed}") if seed else random.Random()
        eg = _EXTRA_GEO[cc]
        city, state, postal = rng.choice(eg["cities"])
        phone_num = rng.randint(1_000_000, 9_999_999) if "%07d" in eg["phone_fmt"] else rng.randint(10_000_000, 99_999_999)
        autofill = BillingIdentity(
            name=f"{rng.choice(eg['first'])} {rng.choice(eg['last'])}",
            line1=f"{rng.randint(1, 999)} {rng.choice(eg['streets'])}",
            city=city,
            state=state,
            postal=postal,
            country=cc,
            phone=eg["phone_fmt"] % phone_num,
            tax_id="",
        )
    else:
        autofill = BillingIdentity(
            name="Alex Taylor",
            line1="100 Main Street",
            city="Capital City",
            state="",
            postal="10001",
            country=cc,
            phone="",
            tax_id="",
        )

    def _pick(key: str, suffix: str, fallback: str) -> str:
        raw_ov = ov.get(key)
        if raw_ov is not None and str(raw_ov).strip():
            return str(raw_ov).strip()
        for prefix in (env_prefix, "PAYRAIL_BILLING_"):
            if not prefix:
                continue
            val = os.environ.get(f"{prefix}{suffix}", "").strip()
            if val:
                return val
        return fallback

    return BillingIdentity(
        name=_pick("name", "NAME", autofill.name),
        line1=_pick("line1", "LINE1", autofill.line1),
        city=_pick("city", "CITY", autofill.city),
        state=_pick("state", "STATE", autofill.state),
        postal=_pick("postal", "POSTAL", _pick("postal_code", "POSTAL_CODE", autofill.postal)),
        country=cc,
        phone=_pick("phone", "PHONE", autofill.phone),
        tax_id=_pick("tax_id", "TAX_ID", autofill.tax_id),
    )
