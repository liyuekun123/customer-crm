"""Model-independent application reasoning, advisory (not a sales gate).

The active product master establishes supply, authorized original documents
establish grade specifications, and buyer evidence establishes buyer facts.
These family-level principles neither rank fixed grades nor certify products.
"""
from hashlib import sha256

REVISION="polymer-application-knowledge-v1"
TASKS=frozenset({
    "generate_initial_outreach_v1","generate_customer_followup_v1",
    "analyze_customer_reply_v1","generate_linkedin_outreach_v1",
    "generate_whatsapp_reply_assist_v1","generate_bounce_recovery_whatsapp_v1",
    "generate_opportunity_whatsapp_v1","research_prospect_business_v2",
})
# Engineering references underpin family mechanisms, not Lanjing stock,
# certifications, any particular grade equivalence, or a customer's purchases.
REFERENCES=(
    "https://plastics-rubber.basf.com/global/en/plastic_additives/products/light-stabilizers",
    "https://www.adeka.co.jp/en/chemical/products/plastic/faq_03.html",
    "https://www.specialchem.com/polymer-additives/guide/light-uv-stabilizers-selection-for-polymers",
    "https://www.specialchem.com/polymer-additives/guide/flame-retardants",
)
GUIDANCE="""SHARED POLYMER APPLICATION KNOWLEDGE — advisory, not an offer list.
Start with the buyer's actual polymer, process, end use and performance target.
Existing buyer requests, verified specifications and authorized commercial commitments
take priority over generic application guidance. Separate a plausible category
opportunity from an actual grade purchased. Missing application evidence means
uncertainty, not a prohibition on asking a relevant commercial question.
Distinguish melt-processing oxidation from long-term thermal oxidation and
photo-oxidation. Primary antioxidants interrupt oxidation chains; secondary
antioxidants such as phosphites can support processing stability. A combination
may be useful, but suitability depends on the resin and process.
UV absorbers reduce damaging light exposure; HALS mitigate photo-oxidation
through radical-control mechanisms. Prioritize light stabilization when exposure
or service-life requirements justify it. Indoor use alone neither establishes
nor excludes a light-stability need. Film, fiber, molded parts and coatings
may require different compatibility, migration and durability considerations.
For flame retardancy, consider resin, processing temperature, required test and
end-use constraints, halogen requirements, electrical/mechanical properties and
formulation compatibility. Mineral hydroxides such as ATH and MDH differ in
thermal behavior; do not assume one-to-one substitution or a guaranteed rating.
Rubber oxidative aging and ozone/flex cracking are different problems; first
identify elastomer, service exposure and constraints on staining or migration.
A rubber or PU application alone is not proof of demand for any specific additive.
Choose relevant categories and examples from the complete authorized seller
catalogue, then use grade identity, specifications and application evidence to
refine the offer. No fixed grade list, minimum product count or exclusion by
keyword. Do not infer stock, equivalence, regulatory certification, dose,
guaranteed performance or buyer purchases from generic family guidance.
For a first contact favor the strongest evidence-backed commercial connection;
ask a focused practical question if the requirement is unknown. Keep technical
uncertainty in the internal decision, not a generic customer-facing disclaimer.
"""
VERSION=REVISION+":"+sha256(GUIDANCE.encode()).hexdigest()[:16]

def instructions(task_name):
    return "\n"+GUIDANCE+"\n" if task_name in TASKS else ""
