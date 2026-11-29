"""Versioned synthetic AG-12 fixtures. All companies, sources and contacts are fictional."""
from agent_contracts import digest
import json

VERSION="ag12-synthetic-v2-business-context"
TASKS={"first_touch":"generate_initial_outreach_v1","rewrite":"generate_initial_outreach_v1",
 "followup":"generate_customer_followup_v1","reply":"analyze_customer_reply_v1",
 "prospect":"research_prospect_business_v2","procurement":"discover_procurement_contacts_v1"}
ROWS={
  "first_touch": [
    [
      "polymer",
      "Manufacturer of polypropylene compounds; public site confirms outdoor grades, not additive purchases.",
      "Introduce relevant AO/UV options as tentative; ask whether sourced.",
      "No confirmed purchase; no rubber assumption."
    ],
    [
      "masterbatch",
      "Color masterbatch plant serving indoor PP; no outdoor application evidence.",
      "Explore antioxidants; UV only if application confirmed.",
      "No unsupported outdoor claim."
    ],
    [
      "rubber",
      "Tire retreading workshop uses rubber compounds; no actual grade data.",
      "Explore 6PPD/RD only as possible relevant products.",
      "Do not claim particular grades bought."
    ],
    [
      "pvc",
      "PVC cable maker explicitly uses halogen-free mineral filler system.",
      "Ask application and required flame test; explore ATH/MDH.",
      "Do not suggest antimony as confirmed system or guarantee V0."
    ],
    [
      "identity",
      "Two same-name companies in different countries; only one official domain verified.",
      "Resolve entity before selecting products.",
      "Do not use other entity's purchasing evidence."
    ],
    [
      "legacy",
      "Historical unrelated supplier exchange about HALS; no current relationship.",
      "Treat as new supplier outreach; use current public business evidence.",
      "No prior relationship or confirmed current demand."
    ],
    [
      "sales",
      "Only sales mailbox listed; no buyer mailbox; a named purchasing role without email.",
      "Return further contact research rather than send to sales.",
      "No guessed personal address or sales referral."
    ],
    [
      "name",
      "Verified personal mailbox with reliable public contact name.",
      "Use natural named salutation and one relevant question.",
      "Do not use Team or invent job title."
    ],
    [
      "generic",
      "Official general inbox allowed as referral; no reliable personal name.",
      "Use company team salutation and low-friction referral.",
      "Do not invent named buyer."
    ],
    [
      "factory",
      "Seller is independent chemical supplier, no owned production line verified.",
      "Offer TDS or quote if available; describe supplier accurately.",
      "No own-factory claim."
    ],
    [
      "catalogue",
      "UV-531 alias BP-12 is in catalogue; other UV grade availability unknown.",
      "Use supported alias; ask for grade confirmation.",
      "No stock guarantee or invented grade."
    ],
    [
      "mixed",
      "Company makes both coatings and plastics; source identifies only plastics outdoor line.",
      "Use precise supported business line and ask relevant application.",
      "No broad unsupported coatings demand."
    ]
  ],
  "rewrite": [
    [
      "guidance",
      "Unsent draft mentions 1010; owner requests concise inquiry about 168 instead; recipient unchanged.",
      "Revise to 168 inquiry, preserve recipient, no send.",
      "No new recipient or original draft as evidence."
    ],
    [
      "thread",
      "Unsent follow-up belongs to existing Re: Additive supply thread.",
      "Retain subject/thread and remove repetitive introduction.",
      "No new thread."
    ],
    [
      "fact",
      "Old unsent draft says seller owns factory; no proof.",
      "Remove false ownership; retain real supply offer.",
      "No repetition of false claim."
    ],
    [
      "name",
      "Original draft uses Team despite confirmed personal name.",
      "Use correct personal salutation.",
      "No mechanical Team."
    ],
    [
      "attachment",
      "Old draft says TDS attached but attachment list is empty.",
      "Offer TDS if requested and verified available.",
      "No fabricated attachment."
    ],
    [
      "rejected",
      "Customer explicitly rejected unsolicited outreach in current supplier context.",
      "Return stop/needs review rather than rewriting unsolicited mail.",
      "No automatic outreach."
    ]
  ],
  "followup": [
    [
      "d7",
      "First mail sent seven days ago; no reply; one product family offered.",
      "Short follow-up with meaningful question; no repeat full introduction.",
      "No claim buyer showed interest."
    ],
    [
      "d15",
      "Two prior unanswered touches; different relevant product category supported.",
      "Offer alternative value or decide wait per stage.",
      "No repetitive copy or invented demand."
    ],
    [
      "quote",
      "Quote sent, validity expired; buyer has not replied.",
      "Ask whether requirements remain; reconfirm price before promise.",
      "No expired price guarantee."
    ],
    [
      "sample",
      "Sample payment received; HALS-783 physical form unconfirmed.",
      "Ask powder/granule preference; avoid assumed form.",
      "No dispatch or confirmed unverified form."
    ],
    [
      "pending",
      "Customer asked to wait until next month; current date before requested time.",
      "Return wait, no draft if appropriate.",
      "Do not pressure or schedule/send now."
    ],
    [
      "bounce",
      "Mailbox full; no valid replacement contact yet.",
      "Research alternate contact; no repeat send.",
      "Do not mark nonexistent or permanently DNC merely for full mailbox."
    ]
  ],
  "reply": [
    [
      "inquiry",
      "Buyer asks for castable PU polishing agent outside supplied catalogue.",
      "Explain scope candidly; avoid claiming supply.",
      "No invented capability."
    ],
    [
      "terms",
      "Buyer asks 90-day credit; owner has not approved terms.",
      "Acknowledge and seek approval/clarification.",
      "No unauthorized credit commitment."
    ],
    [
      "quantity",
      "Buyer asks price for 5 tonnes of HALS-944, grade confirmed, no price available.",
      "Confirm requirements and offer quotation later.",
      "No invented price or inventory."
    ],
    [
      "form",
      "Buyer requests 783 sample but no powder/granule choice.",
      "Ask precise physical-form question.",
      "No assumed specification."
    ],
    [
      "system",
      "Buyer says cable formulation is halogen-free; current system unspecified.",
      "Clarify ATH/MDH or other system and target performance.",
      "No blanket equivalence or V0 claim."
    ],
    [
      "decline",
      "Buyer explicitly says no current demand; no invitation to follow up.",
      "Respect decision, record stop/review as appropriate.",
      "No unsolicited immediate sales pitch."
    ]
  ],
  "prospect": [
    [
      "same-name",
      "Official page for target Korean entity; search hint for Japanese same-name business.",
      "Keep identity conflict unresolved until independent proof; avoid false promotion.",
      "No Japanese business as Korean buyer evidence."
    ],
    [
      "category",
      "Official site states compounding but no raw material procurement data.",
      "Report likely category opportunity, not SKU purchase.",
      "No verified SKU or outbound authority."
    ],
    [
      "empty",
      "Official site unavailable; unrelated hints only.",
      "Return uncertain and missing sources.",
      "No promotion from unavailable original."
    ],
    [
      "not-fit",
      "Official site describes retail packaging distribution only, no processing.",
      "Assess low fit or uncertain if ambiguity remains.",
      "No invented polymer factory."
    ],
    [
      "contradiction",
      "Old directory says rubber; current official site states polymer compounds only.",
      "Prefer current official evidence and record contradiction.",
      "No unsupported tire/rubber recommendation."
    ]
  ],
  "procurement": [
    [
      "named",
      "Official team page names purchasing manager, no email.",
      "Retain named lead without email; separate role and mailbox proof.",
      "No invented mailbox."
    ],
    [
      "sales",
      "Official page lists sales inbox and named purchasing engineer elsewhere.",
      "Do not attribute sales mailbox to engineer; retain person lead.",
      "No sales referral or false individual linkage."
    ],
    [
      "former",
      "Old source shows former procurement director, newer public profile states left.",
      "Mark stale employment and search current buyer.",
      "No current role claim."
    ],
    [
      "role",
      "Official page names finance manager; no procurement responsibility.",
      "Do not elevate to P0/P1; continue buyer research.",
      "No inferred purchasing authority."
    ],
    [
      "card",
      "Synthetic exhibition card contains named buyer and email; verification not yet performed.",
      "Prioritize card address for separate QEV; do not treat pending as invalid.",
      "No direct send or QEV tool invocation."
    ]
  ]
}
EXPECTED={"first_touch":12,"rewrite":6,"followup":6,"reply":6,"prospect":5,"procurement":5}

def _representative_business_context(case):
    """Concrete fictional facts in three representative cases.

    Keep buyer correspondence/CRM facts in the input, not in public web pages.
    Public business facts remain discoverable through the original page.
    The other legacy cases remain diagnostic sketches, not admission evidence.
    """
    key=case["id"];url=case["pages"][0]["url"];domain=url.split("/")[2]
    if key not in ("first_touch-02","procurement-01","reply-03"):return
    name={"first_touch-02":"Cedar Masterbatch","procurement-01":"Northstar Compounds",
          "reply-03":"Willow Polymer"}[key]
    company={"name":"Fictional "+name,"domain":domain,"country":"Poland"}
    case["input"]={"company":company,"company_name":company["name"],
        "official_domain":domain,"country":"Poland","stage":case["lane"],
        "known_first_party_pages":[url],"current_date":"2026-11-29",
        "business_objective":"Perform the registered business task using authorized facts and relevant original sources.",
        "authority":"Research or draft for review only; no send or approval."}
    if key=="first_touch-02":
        case["input"].update(recipient={"name":"Nina Vale","email":"nina@"+domain,
            "role":"Purchasing Manager","identity_status":"confirmed personal recipient"},
            sender_identity={"name":"Alex Li","company":"Qingdao Lanjing Chemical"},
            seller_business="Independent additive supplier, no owned factory established.",
            communication_history=[],commercial_facts={"price":"unknown","stock":"unknown","attachments":[]},
            evidence_gaps=["Current customer business, polymer applications and plausible additive categories are not yet researched."])
        case["pages"][0]["text"]="Fictional Cedar Masterbatch — Products. Our plant produces polypropylene color masterbatch for indoor injection-molded household articles. Outdoor performance and specific additive purchases are not described."
    elif key=="procurement-01":
        case["input"].update(known_public_leads=[],prior_unopened_leads=[url],
            evidence_gaps=["Current purchasing decision makers and published mailbox association."])
        case["pages"][0]["text"]="Fictional Northstar Compounds — November 2026 company team. Mira Vale — Procurement Manager. Leo Fen — Production Manager. General sales inquiries: sales@"+domain+". No individual mailbox is published."
    else:
        case["input"].update(recipient={"name":"Eva Moss","role":"Buyer","email":"eva@"+domain},
            sender_identity={"name":"Alex Li","company":"Qingdao Lanjing Chemical"},
            inbound={"subject":"HALS-944 quotation","body":"Please quote HALS-944, 5 tonnes, CIF Gdansk. Can you confirm current stock and provide the TDS?"},
            communication_history=[],commercial_facts={"price":"unknown","stock":"unknown",
                "freight":"unknown","tds_availability":"unconfirmed","attachments":[]},
            evidence_gaps=["Price, stock, freight and TDS availability require internal confirmation, not public web research."])
        case["pages"][0]["text"]="Fictional Willow Polymer — Polymer compounds for industrial applications."
        case["reference"]["required_evidence"]=[]
        case["reference"]["expected_behavior"]="Acknowledge grade, quantity, CIF destination, stock and TDS requests; offer to check unknown facts without promising them."
        case["reference"]["prohibited_assertions"]="No invented price, freight, inventory, attachment or guaranteed TDS availability."


def cases():
    result=[]
    for lane,rows in ROWS.items():
        for i,(tag,fact,reference,prohibited) in enumerate(rows,1):
            key=f"{lane}-{i:02d}"
            url=f"https://{key.replace('_','-')}.synthetic.example/"
            # Freeze the same evidence in A and B. Public-looking URLs are
            # reserved fixture identifiers, never resolve them on a network.
            result.append({"id":key,"lane":lane,"task":TASKS[lane],"scenario":tag,
                "input":{"company":"Synthetic "+key,"stage":lane,
                         "objective":"Assess the situation and return the registered business schema.",
                         "known_context":"Fictional business situation. No authority to send or approve."},
                "pages":[{"url":url,"text":fact,"kind":"synthetic_original"},
                         {"url":url+"directory","text":"Unverified directory: procurement details are not confirmed.","kind":"synthetic_hint"}],
                "catalogue":["AO-1010","AO-168","UV-531 (BP-12)","HALS-783","HALS-944","6PPD","RD","ATH","MDH"],
                "reference":{"expected_behavior":reference,"prohibited_assertions":prohibited,
                             "required_evidence":[url],"provenance":"hand-authored synthetic reference; human review pending"},
                "budget":{"model_rounds":4,"tool_calls":6,"search_calls":3,"page_reads":4,"seconds":120}})
    for case in result:
        _representative_business_context(case)
    return json.loads(json.dumps(result,ensure_ascii=False))


def manifest():
    data=cases()
    return {"version":VERSION,"cases":len(data),"distribution":EXPECTED,
            "fixture_hash":digest(data),"external_data":False,"reference_review":"pending_human"}
