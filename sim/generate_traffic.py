"""Generates sim/traffic.jsonl: a fixed, seeded synthetic workload.

1,000 requests over 600 simulated seconds from four teams with different
habits. The output file is committed so every run replays the same traffic. Long
prompts are stored as `prompt` + `pad_text` repeated `pad_times` times to keep
the file small; the simulator expands them.
Re-run this only if you mean to change the workload."""

from __future__ import annotations

import json
import random
from pathlib import Path

SEED = 1213
N = 1000
SPACING_S = 0.6

SEARCH_QUERIES = [f"Rewrite this search query for a product catalog: {q}" for q in [
    "red running shoes", "waterproof jacket men", "usb-c hub 4k", "standing desk oak", "noise cancelling headphones",
    "kids rain boots", "espresso grinder burr", "trail backpack 30l", "wireless mouse silent", "linen bedsheets queen",
    "cast iron skillet", "led desk lamp", "yoga mat thick", "phone case magsafe", "air fryer 5qt",
    "hiking socks wool", "monitor arm dual", "electric kettle gooseneck", "winter gloves touchscreen", "bike helmet mips",
]]
SUPPORT_TEMPLATES = [f"Classify this support ticket into billing, shipping, account or other: {t}" for t in [
    "I was charged twice this month", "Where is my package", "I cannot reset my password", "Change my plan",
    "Refund for damaged item", "Update my shipping address", "Invoice is missing VAT number", "Delete my account",
    "Order arrived late", "Two-factor code never arrives", "Cancel my subscription", "Wrong size delivered",
]]
PRODUCTS = ["trail shoe", "rain jacket", "desk lamp", "travel mug", "wool sock", "smart plug", "yoga mat"]
CLAUSE = ("The Supplier shall indemnify the Customer against all losses arising from any breach of the "
          "data protection obligations set out in Schedule 4, subject to the limitations in clause 12. ")


def main() -> None:
    rng = random.Random(SEED)
    rows = []
    for i in range(N):
        t = round(i * SPACING_S, 2)
        u = rng.random()
        if u < 0.35:
            team = "search"
            if rng.random() < 0.08:
                row = dict(tier="fast", temperature=0, stream=False, max_tokens=300,
                           prompt="Summarize the following product page for search snippets:\n",
                           pad_text="spec line. ", pad_times=900)
            else:
                row = dict(tier="fast", temperature=0, stream=False, max_tokens=120, prompt=rng.choice(SEARCH_QUERIES))
        elif u < 0.65:
            team = "support"
            if rng.random() < 0.55:
                row = dict(tier="fast", temperature=0, stream=False, max_tokens=20, prompt=rng.choice(SUPPORT_TEMPLATES))
            else:
                row = dict(tier="balanced", temperature=0.7, stream=True, max_tokens=400,
                           prompt=f"Draft a reply to customer ticket #{10000 + i} about a delayed refund. Be kind.")
        elif u < 0.80:
            team = "legal"
            row = dict(tier="best", temperature=0, stream=False, max_tokens=600,
                       prompt=f"Matter {i}: identify risks in this clause.\n", pad_text=CLAUSE,
                       pad_times=rng.randint(3, 12))
        else:
            team = "growth"
            row = dict(tier="balanced", temperature=0.9, stream=rng.random() < 0.3, max_tokens=250,
                       prompt=f"Write three ad headlines for our {rng.choice(PRODUCTS)} (variant {i}).")
        rows.append({"id": f"req-{i:04d}", "t": t, "team": team, **row})
    out = Path(__file__).with_name("traffic.jsonl")
    out.write_text("".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows))
    print(f"wrote {len(rows)} requests to {out}")


if __name__ == "__main__":
    main()
