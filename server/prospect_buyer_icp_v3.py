"""Buyer-scene retrieval for V3-03. Search intent is never company evidence."""
from __future__ import annotations
import json
import re
import datetime as dt
from collections import Counter
from zoneinfo import ZoneInfo
import prospect_discovery_service as PDS
import qg06_novelty_conversion as NOVELTY

VERSION="buyer-icp-v3"
# Existing product application/buyer keywords determine compatible retrieval scenes.
# These are query templates, not hard eligibility or evidence gates.
SCENES=(
 ("masterbatch","masterbatch manufacturer",("masterbatch","master batch")),
 ("compounder","engineering plastics compounder",("compound","engineering plastics","polyolefin","polypropylene","polyethylene","ABS","polycarbonate")),
 ("agricultural_film","agricultural greenhouse film manufacturer",("film","outdoor plastics","polyolefin","polyethylene","agricultural")),
 ("pipe","plastic PE PVC pipe manufacturer",("pipe","PVC","polyethylene","polyolefin")),
 ("cable","wire cable insulation compound manufacturer",("cable","wire","PVC","polyolefin")),
 ("rubber","rubber compound tire retreading manufacturer",("rubber","tire","tyre","elastomer")),
 ("flame_retardant","flame retardant plastics compound manufacturer",("flame retardant","engineering plastics","cable","fire retardant")),
 ("coating","industrial coatings paint manufacturer",("coating","paint","adhesive","ink")),
 ("distributor","polymer additives distributor",("distributor","trader")),
)
# Country label, language, nine native industrial search phrases. English remains an alternative.
LOCALES={
 "it":("produttore masterbatch","produttore compound tecnopolimeri","produttore film agricoli serre","produttore tubi plastica PE PVC","produttore compound cavi elettrici","produttore mescole gomma ricostruzione pneumatici","produttore compound plastici ignifughi","produttore vernici rivestimenti industriali","distributore additivi polimerici"),
 "nl":("masterbatch producent","kunststof compounder","producent landbouwfolie kasfolie","producent kunststof buizen PE PVC","producent kabelcompound","rubbermengsels bandenvernieuwing producent","producent vlamvertragende kunststof compounds","producent industriële coatings","distributeur polymeeradditieven"),
 "fr":("fabricant masterbatch","fabricant compounds plastiques techniques","fabricant films agricoles serre","fabricant tubes plastiques PE PVC","fabricant compounds câbles électriques","fabricant mélanges caoutchouc rechapage pneus","fabricant compounds plastiques ignifugés","fabricant peintures revêtements industriels","distributeur additifs polymères"),
 "de":("Masterbatch Hersteller","Kunststoff Compoundeur technische Kunststoffe","Agrarfolie Gewächshausfolie Hersteller","Kunststoffrohre PE PVC Hersteller","Kabelcompound Hersteller","Gummimischungen Reifenrunderneuerung Hersteller","flammgeschützte Kunststoffcompounds Hersteller","Industrielacke Beschichtungen Hersteller","Polymeradditive Distributor"),
 "es":("fabricante masterbatch","fabricante compuestos plásticos técnicos","fabricante películas agrícolas invernadero","fabricante tuberías plásticas PE PVC","fabricante compuestos para cables eléctricos","fabricante mezclas caucho recauchutado neumáticos","fabricante compuestos plásticos ignífugos","fabricante pinturas recubrimientos industriales","distribuidor aditivos para polímeros"),
 "pt":("fabricante masterbatch","fabricante compostos plásticos engenharia","fabricante filmes agrícolas estufas","fabricante tubos plásticos PE PVC","fabricante compostos para cabos elétricos","fabricante compostos borracha recapagem pneus","fabricante compostos plásticos retardantes de chama","fabricante tintas revestimentos industriais","distribuidor aditivos para polímeros"),
 "pl":("producent masterbatch koncentratów","producent compoundów tworzyw technicznych","producent folii rolniczej szklarniowej","producent rur PE PVC","producent mieszanek kablowych","producent mieszanek gumowych bieżnikowanie opon","producent tworzyw trudnopalnych compoundów","producent farb powłok przemysłowych","dystrybutor dodatków do polimerów"),
 "tr":("masterbatch üreticisi","mühendislik plastikleri kompaund üreticisi","tarım sera filmi üreticisi","PE PVC plastik boru üreticisi","kablo kompaund üreticisi","kauçuk hamuru lastik kaplama üreticisi","alev geciktirici plastik kompaund üreticisi","endüstriyel boya kaplama üreticisi","polimer katkı maddeleri distribütörü"),
 "vi":("nhà sản xuất hạt màu masterbatch","nhà sản xuất nhựa kỹ thuật compound","nhà sản xuất màng nông nghiệp nhà kính","nhà sản xuất ống nhựa PE PVC","nhà sản xuất hạt nhựa compound cáp điện","nhà sản xuất cao su hỗn hợp đắp lốp","nhà sản xuất nhựa compound chống cháy","nhà sản xuất sơn phủ công nghiệp","nhà phân phối phụ gia polymer"),
 "th":("โรงงานผลิตมาสเตอร์แบทช์","ผู้ผลิตคอมพาวด์พลาสติกวิศวกรรม","โรงงานผลิตฟิล์มเกษตรโรงเรือน","โรงงานผลิตท่อพลาสติก PE PVC","ผู้ผลิตคอมพาวด์สายไฟ","โรงงานผสมยาง หล่อดอกยาง","ผู้ผลิตคอมพาวด์พลาสติกหน่วงไฟ","โรงงานผลิตสีอุตสาหกรรม","ผู้จัดจำหน่ายสารเติมแต่งพลาสติก"),
 "id":("produsen masterbatch","produsen kompon plastik teknik","produsen film plastik pertanian rumah kaca","produsen pipa plastik PE PVC","produsen kompon kabel listrik","produsen kompon karet vulkanisir ban","produsen kompon plastik tahan api","produsen cat pelapis industri","distributor aditif polimer"),
 "ms":("pengilang masterbatch","pengilang kompaun plastik kejuruteraan","pengilang filem pertanian rumah hijau","pengilang paip plastik PE PVC","pengilang kompaun kabel elektrik","pengilang kompaun getah tayar celup","pengilang kompaun plastik kalis api","pengilang cat salutan industri","pengedar bahan tambah polimer"),
 "ko":("마스터배치 제조업체","엔지니어링 플라스틱 컴파운드 제조업체","농업용 온실 필름 제조업체","PE PVC 플라스틱 파이프 제조업체","전선 케이블 컴파운드 제조업체","고무 배합 재생 타이어 제조업체","난연 플라스틱 컴파운드 제조업체","산업용 도료 코팅 제조업체","고분자 첨가제 유통 업체"),
 "ja":("マスターバッチ 製造メーカー","エンジニアリングプラスチック コンパウンド メーカー","農業用 温室フィルム メーカー","PE PVC 樹脂パイプ メーカー","電線 ケーブル コンパウンド メーカー","ゴム配合 更生タイヤ メーカー","難燃樹脂 コンパウンド メーカー","工業用 塗料 コーティング メーカー","樹脂添加剤 商社"),
 "zh-Hant":("色母粒 製造廠","工程塑膠 改質複合材料 製造廠","農業溫室薄膜 製造廠","PE PVC 塑膠管 製造廠","電線電纜 塑膠料 製造廠","橡膠混煉 翻新輪胎 工廠","阻燃塑膠 改質材料 製造廠","工業塗料 製造廠","塑膠添加劑 經銷商"),
 "ar":("مصنع ماسترباتش","مصنع مركبات البلاستيك الهندسي","مصنع أفلام زراعية للبيوت المحمية","مصنع أنابيب بلاستيك PE PVC","مصنع مركبات عزل الكابلات","مصنع خلطات المطاط تجديد الإطارات","مصنع مركبات بلاستيك مثبطة للهب","مصنع دهانات صناعية","موزع إضافات البوليمرات"),
 "cs":("výrobce masterbatch","výrobce plastových kompaundů","výrobce zemědělských fólií","výrobce plastových trubek PE PVC","výrobce kabelových směsí","výrobce gumárenských směsí protektorování","výrobce nehořlavých plastových směsí","výrobce průmyslových nátěrů","distributor polymerních aditiv"),
 "ro":("producător masterbatch","producător compounduri plastice","producător folii agricole sere","producător țevi PE PVC","producător compounduri cabluri","producător amestecuri cauciuc reșapare","producător compounduri ignifuge","producător vopsele industriale","distribuitor aditivi polimeri"),
}
MARKETS={
 "Italy":("it","Italia"),"Netherlands":("nl","Nederland"),"France":("fr","France"),"Germany":("de","Deutschland"),"Belgium":("nl","België"),
 "Spain":("es","España"),"Argentina":("es","Argentina"),"Mexico":("es","México"),"Chile":("es","Chile"),"Brazil":("pt","Brasil"),"Portugal":("pt","Portugal"),
 "Poland":("pl","Polska"),"Turkey":("tr","Türkiye"),"Vietnam":("vi","Việt Nam"),"Thailand":("th","ประเทศไทย"),"Indonesia":("id","Indonesia"),
 "Malaysia":("ms","Malaysia"),"South Korea":("ko","한국"),"Japan":("ja","日本"),"Taiwan":("zh-Hant","台灣"),
 "UAE":("ar","الإمارات"),"Saudi Arabia":("ar","السعودية"),"Egypt":("ar","مصر"),"Czech Republic":("cs","Česko"),"Romania":("ro","România"),
}
def active_catalog(conn):
    return [dict(r) for r in conn.execute("SELECT * FROM discovery_products WHERE is_active=1 ORDER BY product_code")]

def _terms(product):
    return " ".join(str(product.get(k) or "") for k in ("category","application_keywords_json","buyer_type_keywords_json")).casefold()

def compatible(products,scene):
    terms=next(x[2] for x in SCENES if x[0]==scene)
    return [p for p in products if any(t.casefold() in _terms(p) for t in terms)]

def plan(conn,country,seed_codes,*,limit=PDS.MAX_QUERIES_PER_RUN,as_of=None):
    products=active_catalog(conn)
    lang,label=MARKETS.get(country,("en",country))
    history=NOVELTY.recent_executed(conn,country=country,product_codes=list(seed_codes),as_of=as_of)["queries"]
    # Rotate by exact actual-query history; neither seed nor category is a search partition.
    queries=[]
    for index,(scene,english,_) in enumerate(SCENES):
        supported=compatible(products,scene)
        if not supported: continue
        anchor=supported[0]
        variants=[(lang,LOCALES[lang][index]+" "+label),("en",english+" "+country)] if lang!="en" else [("en",english+" "+country)]
        for language,text in variants:
            queries.append({"query":text,"query_type":"application" if scene!="distributor" else "buyer_type",
                "country":country,"product_code":anchor["product_code"],"category":anchor["category"],
                "buyer_icp":scene,"language":language,"intent_version":VERSION,
                "compatible_categories":sorted({p["category"] for p in supported}),
                "retrieval_only":True})
    # Novel queries first, local language before English, distinct scenes before second-language probes.
    queries.sort(key=lambda q:(NOVELTY._normalized(q["query"]) in history,
        history.get(NOVELTY._normalized(q["query"]),""),
        q["language"]=="en" and lang!="en",
        next(i for i,s in enumerate(SCENES) if s[0]==q["buyer_icp"])))
    return queries[:max(1,min(int(limit),PDS.MAX_QUERIES_PER_RUN))]

def lineage(query):
    if query.get("intent_version")!=VERSION:return {}
    out={"buyer_icp":query.get("buyer_icp"),"language":query.get("language"),
            "intent_version":VERSION,"retrieval_only":True}
    if query.get("lookalike_profile_id"):out["lookalike_profile_id"]=query["lookalike_profile_id"]
    return out


# Retrieval-only vocabulary. An industrial noun and a company role are needed
# to spend a bounded research slot; these do not authorize candidate promotion.
LOCAL_ROLE=("pengilang","pengedar","produttore","producent","fabricant","hersteller","fabricante","üreticisi","nhà sản xuất","ผู้ผลิต","โรงงาน","produsen","제조업체","メーカー","製造廠","مصنع","výrobce","producător","distributeur","distribuidor","distribütörü","nhà phân phối","ผู้จัดจำหน่าย","유통","商社","經銷商","موزع","dystrybutor","distributor")
LOCAL_INDUSTRY=("kompaun","getah","filem","paip","salutan","masterbatch","compound","kunststoff","kunststof","plastique","plástico","plastica","tworzyw","plastik","nhựa","พลาสติก","플라스틱","マスターバッチ","プラスチック","塑膠","色母粒","البلاستيك","ماسترباتش","plastových","plastice","caoutchouc","caucho","borracha","kauçuk","cao su","rubber","gomma","ยาง","고무","ゴム","橡膠","المطاط","film","folie","folii","フィルム","薄膜","膜","màng","ฟิล์ม","tubi","tubes","tubos","tuberías","rur","boru","ống","ท่อ","파이프","パイプ","塑膠管","أنابيب","cable","cavi","kabel","câble","cablu","สายไฟ","케이블","電線","電纜","الكابلات","coating","vernici","vernis","peinture","pintura","tintas","lakke","farb","boya","sơn","도료","塗料","دهانات","nátěr","vopsele","additivi","additifs","aditivos","additive","katkı","phụ gia","添加剤","添加劑","إضافات")

# Evidence from a fetched page, not the search query. Use explicit manufacture
# phrases and a product-output noun in the same clause; keep as application
# evidence only, never infer a purchased grade or override negative buyer roles.
OUTPUTS={
 "masterbatch":("masterbatch","master batch"),
 "compounder":("plastic compounds","polymer compounds","engineering plastics","plastic compound"),
 "agricultural_film":("agricultural film","greenhouse film","agricultural plastic film","plastic film"),
 "pipe":("plastic pipes","plastic pipe","pvc pipes","pvc pipe","pe pipes","polyethylene pipes","hdpe pipes"),
 "cable":("cable compounds","cable compound","wire and cable","cable insulation compounds"),
 "rubber":("rubber compounds","rubber compound","rubber products","retreaded tires","retreaded tyres","tire retreading","tyre retreading","tread rubber"),
 "flame_retardant":("flame retardant compounds","flame retardant plastics","fire resistant plastic compounds","flame-retardant plastic compounds"),
 "coating":("industrial coatings","industrial paints","protective coatings","paints and coatings"),
}
def evidence_scene(pages):
    hits=[]
    for page in pages or []:
        if not isinstance(page,dict) or not page.get("url"):continue
        text=" ".join(str(page.get("text") or "").casefold().split())
        for scene,terms in OUTPUTS.items():
            for term in terms:
                # Own production, not "machines for..." or "suppliers to...".
                pattern=r"\b(?:we (?:manufacture|produce|make)|(?:manufacturer|producer) of)\s+(?:(?:high-quality|high-performance|custom|recycled|virgin|specialty|specialised|specialized|technical|various)\s+){0,3}"+re.escape(term)+r"\b"
                if re.search(pattern,text):
                    hits.append({"buyer_icp":scene,"source_url":page["url"],"output":term})
                    break
        for index,(scene,_,_) in enumerate(SCENES[:-1]):
            if any(x["buyer_icp"]==scene and x["source_url"]==page["url"] for x in hits):
                continue
            for language,phrases in LOCALES.items():
                phrase=phrases[index].casefold()
                if phrase in text:
                    hits.append({"buyer_icp":scene,"source_url":page["url"],"output":phrase,"language":language})
                    break
    return hits

def report(conn,*,as_of=None):
    now=as_of or dt.datetime.now(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None)
    if now.tzinfo: now=now.astimezone(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None)
    since=(now-dt.timedelta(hours=48)).strftime("%Y-%m-%d %H:%M:%S")
    counters=Counter();scenes=Counter();languages=Counter()
    for r in conn.execute("""SELECT progress_json FROM discovery_runs
        WHERE created_by='daily_acquisition' AND started_at>=? AND started_at<=?""",
        (since,now.strftime("%Y-%m-%d %H:%M:%S"))):
        progress=NOVELTY._object(r[0])
        if (progress.get("strategy_context") or {}).get("v3_buyer_icp",{}).get("version")==VERSION:
            counters["planned_runs"]+=1
        for q in progress.get("v3_query_outcomes") or []:
            if not isinstance(q,dict) or q.get("intent_version")!=VERSION:continue
            counters[str(q.get("status") or "unknown")]+=1
            if q.get("status")=="success":
                scenes[str(q.get("buyer_icp"))]+=1
                languages[str(q.get("language"))]+=1
    return {"version":VERSION,"active_catalog_count":len(active_catalog(conn)),
        "configured_scenes":[x[0] for x in SCENES],"localized_markets":len(MARKETS),
        "observed_48h":dict(counters),"successful_queries_by_scene":dict(scenes),
        "successful_queries_by_language":dict(languages),"no_purchase_inference":True}
