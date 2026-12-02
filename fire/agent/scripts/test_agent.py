"""Run the agent against a sample inquiry to verify end-to-end behavior.

Usage:
    .venv/bin/python scripts/test_agent.py            # uses canned sample
    .venv/bin/python scripts/test_agent.py FILE       # reads inquiry text from FILE
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent import AgentInput, run  # noqa: E402

SAMPLES = [
    AgentInput(
        sender="ravi.purchase@somecorp.in",
        sender_name="Ravi",
        subject="Enquiry — ABC fire extinguishers for new office",
        body=(
            "Hello,\n\n"
            "We are setting up a new office in Andheri, Mumbai and need to procure "
            "around 25 fire extinguishers — mostly 4kg ABC type, plus a few 2kg CO2 for the "
            "server room. Kindly share your best price list and availability.\n\n"
            "Also, are these ISI marked? We will need GST invoice.\n\n"
            "Regards,\nRavi Kumar\nFacilities, SomeCorp Pvt Ltd"
        ),
    ),
    AgentInput(
        sender="anita@batterystartup.in",
        sender_name="Anita",
        subject="Lithium battery fire extinguisher — quote needed",
        body=(
            "Hi,\n\nWe manufacture EV battery packs. We need to install fire extinguishers "
            "rated for lithium-ion battery fires in our assembly line. Please share the "
            "specs and pricing for your Lith-Ex range.\n\nThanks,\nAnita"
        ),
    ),
    AgentInput(
        sender="dealer.jaipur@rajasthanfire.in",
        sender_name="Suresh",
        subject="RE: Dealer pricing for ABC and CO2 extinguishers",
        body=(
            "Dear Sir,\n\nFurther to our discussion, please share dealer pricing for "
            "ABC 1kg, 2kg, 4kg, 6kg, 9kg and CO2 2kg, 4.5kg. We are an authorized reseller "
            "in Rajasthan and have an existing dealer code with you.\n\n"
            "We also want to know about Lith-Ex availability and dealer terms.\n\nRegards,\nSuresh"
        ),
    ),
]


def main() -> None:
    if len(sys.argv) > 1:
        path = Path(sys.argv[1])
        text = path.read_text()
        inp = AgentInput(
            sender="test@example.com",
            subject=path.stem,
            body=text,
        )
        samples = [inp]
    else:
        samples = SAMPLES

    for inp in samples:
        print("=" * 80)
        print(f"FROM:    {inp.sender}")
        print(f"SUBJECT: {inp.subject}")
        print("---")
        print(inp.body)
        print("=" * 80)
        out = run(inp)
        print("\n[Classification]")
        print(json.dumps(out.classification, indent=2, ensure_ascii=False))
        print(f"\n[Catalog hits] ({len(out.catalog_hits)})")
        for p in out.catalog_hits[:6]:
            line = f"  - {p.name} | cap={p.capacity}"
            if p.customer_price is not None:
                line += f" | customer Rs.{p.customer_price}"
            if p.dealer_price is not None:
                line += f" | dealer Rs.{p.dealer_price}"
            print(line)
        print(f"\n[Corpus hits] ({len(out.corpus_hits)})")
        for c in out.corpus_hits[:3]:
            print(f"  - {c.inquiry_date} | {c.inquiry_from} | {c.inquiry_subject[:70]}")
        if out.draft:
            print("\n[Draft]")
            print(out.draft)
        else:
            print("\n[No draft — classifier said not an inquiry.]")
        print("\n")


if __name__ == "__main__":
    main()
