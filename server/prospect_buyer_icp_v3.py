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
# Wave-1 and Wave-2 sub-niche industrial buyer queries (activated automatically
# once a market already has >= 4 recent executed queries, multiplying fresh
# retrieval coverage 3x without altering primary Wave-0 rotation contracts).
ENGLISH_WAVES=(
 {
  "masterbatch":"color white black filler masterbatch manufacturer",
  "compounder":"polypropylene polyethylene PVC compound manufacturer",
  "agricultural_film":"geomembrane mulch greenhouse plastic film manufacturer",
  "pipe":"HDPE PPR corrugated plastic pipe extrusion manufacturer",
  "cable":"XLPE PVC wire cable sheathing compound manufacturer",
  "rubber":"technical rubber hose seal EPDM compound manufacturer",
  "flame_retardant":"halogen free flame retardant HFFR polymer compound manufacturer",
  "coating":"powder coating marine protective paint manufacturer",
  "distributor":"plastic resin masterbatch chemical additives distributor",
 },
 {
  "masterbatch":"UV stabilizer additive CaCO3 masterbatch producer",
  "compounder":"recycled polyolefin PP HDPE recompound extrusion manufacturer",
  "agricultural_film":"BOPP blown stretch packaging plastic film manufacturer",
  "pipe":"PVC window profile WPC decking extrusion manufacturer",
  "cable":"automotive wire harness power cable insulation manufacturer",
  "rubber":"conveyor belt molded rubber elastomer manufacturer",
  "flame_retardant":"UL94 V0 polyamide PBT ABS engineering compound manufacturer",
  "coating":"hot melt adhesive polyurethane sealant ink manufacturer",
  "distributor":"specialty chemicals polymer stabilizer supplier distributor",
 },
)
LOCAL_WAVES={
 "de":(
  ("Farbmasterbatch Weißmasterbatch Additivmasterbatch Hersteller","Polypropylen Polyethylen PVC Compound Hersteller","Geomembran Mulchfolie Agrarfolie Hersteller","HDPE PPR Kunststoffrohr Extrusion Hersteller","XLPE PVC Kabelmantel Compound Hersteller","technische Gummi Formteile EPDM Mischungen Hersteller","halogenfreie flammgeschützte HFFR Compounds Hersteller","Pulverlack Korrosionsschutz Industrielack Hersteller","Kunststoffrohstoffe Masterbatch Additive Großhandel"),
  ("UV Stabilisator Additiv Masterbatch Produzent","Rezyklat PP HDPE Kunststoff Recompound Hersteller","BOPP Blasfolie Stretchfolie Verpackungsfolie Hersteller","PVC Fensterprofil WPC Extrusion Hersteller","Automobil Kabelbaum Leitungen Isolierung Hersteller","Förderband Gummiprofile Elastomer Hersteller","UL94 V0 Polyamid PBT ABS Compound Hersteller","Schmelzklebstoff Polyurethan Dichtstoff Hersteller","Spezialchemikalien Polymerstabilisatoren Distributor"),
 ),
 "it":(
  ("produttore masterbatch colore bianco nero additivi","produttore compound polipropilene polietilene PVC","produttore geomembrane film pacciamatura agricoltura","produttore tubi HDPE PPR estrusione plastica","produttore mescole XLPE PVC guaine cavi","produttore articoli tecnici gomma EPDM mescole","produttore compound ignifughi HFFR senza alogeni","produttore vernici in polvere protettive industriali","distributore resine plastiche masterbatch additivi"),
  ("produttore masterbatch stabilizzanti UV CaCO3","produttore granuli riciclati PP HDPE ricompound","produttore film BOPP stretch imballaggio plastico","produttore profili finestre PVC WPC estrusione","produttore cavi elettrici cablaggi isolamento","produttore nastri trasportatori gomma elastomeri","produttore tecnopolimeri PA6 PBT ABS autoestinguenti","produttore adesivi hot melt sigillanti poliuretano","distributore specialità chimiche stabilizzanti polimeri"),
 ),
 "fr":(
  ("fabricant masterbatch couleur blanc noir additifs","fabricant compound polypropylène polyéthylène PVC","fabricant géomembrane film paillage agricole","fabricant tubes PEHD PPR extrusion plastique","fabricant compound XLPE PVC gaine câble","fabricant pièces techniques caoutchouc EPDM","fabricant compounds ignifuges HFFR sans halogène","fabricant peinture poudre revêtement anticorrosion","distributeur résines plastiques masterbatch additifs"),
  ("fabricant masterbatch stabilisant UV CaCO3","fabricant granulés recyclés PP PEHD compoundage","fabricant film BOPP film étirable emballage plastique","fabricant profilés fenêtres PVC WPC extrusion","fabricant câbles automobiles isolation électrique","fabricant bandes transporteuses élastomères caoutchouc","fabricant polyamide PBT ABS ignifugé UL94","fabricant adhésifs thermofusibles mastics polyuréthane","distributeur chimie de spécialité stabilisants polymères"),
 ),
 "es":(
  ("fabricante masterbatch color blanco negro aditivos","fabricante compuestos polipropileno polietileno PVC","fabricante geomembrana film acolchado agrícola","fabricante tuberías HDPE PPR extrusión plástica","fabricante compuestos XLPE PVC cubierta cables","fabricante piezas técnicas caucho EPDM mezclas","fabricante compuestos ignífugos HFFR libres halógenos","fabricante pintura en polvo recubrimientos industriales","distribuidor resinas plásticas masterbatch aditivos"),
  ("fabricante masterbatch estabilizante UV CaCO3","fabricante granza reciclada PP HDPE recompuesto","fabricante film BOPP film estirable embalaje plástico","fabricante perfiles ventanas PVC WPC extrusión","fabricante cables eléctricos aislamiento automotriz","fabricante bandas transportadoras elastómeros caucho","fabricante poliamida PBT ABS ignífugo UL94","fabricante adhesivos hot melt selladores poliuretano","distribuidor especialidades químicas estabilizantes polímeros"),
 ),
 "nl":(
  ("kleur wit zwart additief masterbatch producent","polypropyleen polyethyleen PVC compound producent","geomembraan landbouwfolie kuilfolie producent","HDPE PPR kunststof buizen extrusie producent","XLPE PVC kabelmantel compound producent","technisch rubber EPDM rubbermengsels producent","halogeenvrije vlamvertragende HFFR compounds producent","poedercoating industriële beschermende coatings producent","distributeur kunststofgrondstoffen masterbatch additieven"),
  ("UV stabilisator additief masterbatch leverancier","gerecycled PP HDPE kunststof recompound producent","BOPP rekfolie verpakkingsfolie kunststof producent","PVC raamprofielen WPC extrusie producent","stroomkabel kabelisolatie producent","transportbanden rubberprofielen elastomeer producent","UL94 V0 polyamide PBT ABS compounds producent","smeltlijm polyurethaan kit lijm producent","distributeur speciaalchemie polymeerstabilisatoren"),
 ),
 "pl":(
  ("producent koncentratów barwiących masterbatch biały czarny","producent granulatów PP PE PVC compound","producent geomembran folii rolniczych ściółkujących","producent rur HDPE PPR kanalizacyjnych tworzywowych","producent granulatów kablowych XLPE PVC","producent wyrobów gumowych mieszanek EPDM","producent tworzyw bezhalogenowych trudnopalnych HFFR","producent farb proszkowych powłok antykorozyjnych","dystrybutor tworzyw sztucznych masterbatch dodatków"),
  ("producent koncentratów UV dodatków CaCO3 masterbatch","producent regranulatów PP HDPE recykling tworzyw","producent folii BOPP stretch opakowaniowych","producent profili okiennych PVC desek WPC","producent przewodów kabli izolacji elektrycznej","producent taśm przenośnikowych elastomerów gumowych","producent poliamidu PBT ABS uniepalnionego UL94","producent klejów termotopliwych uszczelniaczy poliuretanowych","dystrybutor chemii specjalistycznej stabilizatorów polimerów"),
 ),
 "pt":(
  ("fabricante masterbatch cor branco preto aditivos","fabricante compostos polipropileno polietileno PVC","fabricante geomembrana filme agrícola mulching","fabricante tubos PEAD PPR extrusão plásticos","fabricante compostos XLPE PVC cabos elétricos","fabricante artefatos borracha EPDM compostos","fabricante compostos retardantes chama HFFR","fabricante tintas em pó revestimentos industriais","distribuidor resinas plásticas masterbatch aditivos"),
  ("fabricante masterbatch estabilizante UV CaCO3","fabricante resina reciclada PP PEAD composto","fabricante filme BOPP filme stretch embalagem","fabricante perfis PVC janelas WPC extrusão","fabricante cabos elétricos isolamento automotivo","fabricante correias transportadoras elastômeros","fabricante poliamida PBT ABS antichama UL94","fabricante adesivos hot melt selantes poliuretano","distribuidor especialidades químicas estabilizantes polímeros"),
 ),
 "cs":(
  ("výrobce barevných koncentrátů masterbatch aditiva","výrobce plastových granulátů PP PE PVC","výrobce geomembrán zemědělských fólií","výrobce plastových trubek HDPE PPR extruze","výrobce kabelových směsí XLPE PVC","výrobce technické pryže EPDM směsí","výrobce bezhalogenových nehořlavých směsí HFFR","výrobce práškových barev průmyslových laků","distributor plastových granulátů masterbatch aditiv"),
  ("výrobce UV stabilizátorů masterbatch CaCO3","výrobce recyklovaných granulátů PP HDPE regranulát","výrobce BOPP stretch obalových fólií","výrobce PVC okenních profilů WPC extruze","výrobce elektrických kabelů izolace","výrobce dopravních pásů pryžových elastomerů","výrobce polyamidu PBT ABS nehořlavých plastů","výrobce tavných lepidel polyuretanových tmelů","distributor speciálních chemikálií stabilizátorů polymerů"),
 ),
 "ro":(
  ("producător masterbatch color alb negru aditivi","producător granule compuși polipropilenă polietilenă PVC","producător geomembrane folie mulcire agricolă","producător țevi HDPE PPR extrudare plastic","producător compounduri cabluri XLPE PVC","producător articole tehnice cauciuc EPDM","producător compounduri ignifuge HFFR fără halogeni","producător vopsele pulbere acoperiri industriale","distribuitor materii prime plastice masterbatch aditivi"),
  ("producător masterbatch stabilizator UV CaCO3","producător granule reciclate PP HDPE regranulat","producător folie BOPP folie stretch ambalaje","producător profile ferestre PVC WPC extrudare","producător cabluri electrice izolații auto","producător benzi transportoare elastomeri cauciuc","producător poliamidă PBT ABS ignifugat UL94","producător adezivi hot melt etanșanți poliuretanici","distribuitor produse chimice speciale stabilizatori polimeri"),
 ),
 "ko":(
  ("컬러 화이트 블랙 기능성 마스터배치 제조","폴리프로필렌 폴리에틸렌 PVC 컴파운드 제조","농업용 멀칭필름 지오멤브레인 필름 제조","HDPE PPR 플라스틱 파이프 압출 제조","XLPE PVC 전선 피복 컴파운드 제조","산업용 고무 호스 EPDM 컴파운드 제조","무할로겐 난연 HFFR 플라스틱 컴파운드 제조","분체도료 방청 산업용 코팅제 제조","플라스틱 수지 마스터배치 첨가제 유통"),
  ("UV 안정제 탄산칼슘 기능성 마스터배치 제조","재활용 PP HDPE 재생 컴파운드 펠렛 제조","BOPP 포장필름 스트레치필름 제조업체","PVC 창호 프로파일 WPC 합성목재 압출 제조","자동차 와이어하네스 전력케이블 절연 제조","컨베이어벨트 고무 성형 엘라스토머 제조","UL94 V0 폴리아미드 PBT ABS 엔지니어링 플라스틱 제조","핫멜트 접착제 폴리우레탄 실란트 제조","특수화학 고분자 안정제 첨가제 수입 유통"),
 ),
 "ms":(
  ("pengilang masterbatch warna putih hitam bahan tambah","pengilang kompaun polipropilena polietilena PVC","pengilang filem pertanian geomembran plastik","pengilang paip HDPE PPR penyemperitan plastik","pengilang kompaun kabel XLPE PVC penebat","pengilang produk getah industri EPDM kompaun","pengilang kompaun kalis api HFFR tanpa halogen","pengilang cat serbuk salutan pelindung industri","pengedar resin plastik masterbatch bahan tambah"),
  ("pengilang masterbatch penstabil UV CaCO3","pengilang resin kitar semula PP HDPE kompaun","pengilang filem pembungkusan BOPP stretch plastik","pengilang profil tingkap PVC WPC penyemperitan","pengilang kabel kuasa pendawaian automotif","pengilang tali sawat getah elastomer acuan","pengilang poliamida PBT ABS kompaun kejuruteraan","pengilang pelekat hot melt poliuretana sealant","pengedar bahan kimia khas penstabil polimer"),
 ),
 "vi":(
  ("nhà sản xuất hạt nhựa màu trắng đen phụ gia masterbatch","nhà sản xuất hạt nhựa compound PP PE PVC","nhà sản xuất màng phủ nông nghiệp màng chống thấm HDPE","nhà sản xuất ống nhựa HDPE PPR ép đùn","nhà sản xuất hạt nhựa bọc cáp điện XLPE PVC","nhà sản xuất cao su kỹ thuật EPDM gioăng ống","nhà sản xuất nhựa compound chống cháy không halogen HFFR","nhà sản xuất sơn tĩnh điện sơn công nghiệp","nhà phân phối hạt nhựa nguyên sinh masterbatch phụ gia"),
  ("nhà sản xuất hạt phụ gia chống tia UV CaCO3 masterbatch","nhà sản xuất hạt nhựa tái sinh PP HDPE compound","nhà sản xuất màng BOPP màng căng PE bao bì nhựa","nhà sản xuất thanh profile cửa nhựa PVC gỗ nhựa WPC","nhà sản xuất dây cáp điện ô tô cách điện","nhà sản xuất băng tải cao su kỹ thuật elastomer","nhà sản xuất nhựa kỹ thuật PA PBT ABS chống cháy UL94","nhà sản xuất keo nóng chảy hot melt keo polyurethane","nhà phân phối hóa chất đặc dụng chất ổn định polymer"),
 ),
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

def _extract_wave(raw) -> str:
    if raw in (0, 1, 2) and not isinstance(raw, bool):
        return str(int(raw))
    if isinstance(raw, str) and raw.strip() in {"0", "1", "2"}:
        return raw.strip()
    return "legacy_unknown"


def wave_performance(conn, *, country: str | None = None, as_of=None, days: int = 14) -> dict:
    """Aggregate real per-wave retrieval, duplicate, and buyer-yield stats.

    Historical outcomes without an explicit `wave` field are isolated under
    `legacy_unknown` rather than guessed into Wave-0.
    """
    now = as_of or dt.datetime.now(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None)
    if now.tzinfo:
        now = now.astimezone(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None)
    since = (now - dt.timedelta(days=max(1, int(days)))).strftime("%Y-%m-%d %H:%M:%S")
    until = now.strftime("%Y-%m-%d %H:%M:%S")
    buckets = {
        k: {
            "executed_queries": 0,
            "failed_queries": 0,
            "search_results": 0,
            "measured_duplicate_queries": 0,
            "measured_duplicate_results": 0,
            "duplicate_or_existing_hits": 0,
            "estimated_legacy_duplicate_hits": 0,
            "new_candidates": 0,
            "new_real_buyers": 0,
            "qualified_candidates": 0,
            "promoted_to_crm": 0,
        }
        for k in ("0", "1", "2", "legacy_unknown")
    }
    country_norm = str(country or "").strip().casefold()
    run_ids: list[str] = []
    for row in conn.execute(
        """SELECT id, country_scope, progress_json, funnel_stats_json
           FROM discovery_runs
           WHERE created_by='daily_acquisition' AND started_at>=? AND started_at<=?""",
        (since, until),
    ):
        if country_norm:
            try:
                scope = json.loads(row["country_scope"] or "[]")
            except (TypeError, ValueError):
                scope = []
            if not any(str(c or "").strip().casefold() == country_norm for c in scope):
                continue
        run_ids.append(str(row["id"]))
        progress = NOVELTY._object(row["progress_json"])
        funnel = NOVELTY._object(row["funnel_stats_json"])
        run_dup_total = (
            int(funnel.get("duplicate_domain_in_run") or 0)
            + int(funnel.get("existing_prospect_or_crm") or 0)
            + int(funnel.get("existing_prospect_already_matched") or 0)
        )
        run_res_total = int(funnel.get("search_result") or 0)
        outcomes = [
            q for q in (progress.get("v3_query_outcomes") or [])
            if isinstance(q, dict) and (q.get("intent_version") == VERSION or "wave" in q)
        ]
        # Only explicit per-query `duplicate_hits` enter real duplicate_rate and
        # dynamic wave scoring. Historical runs without per-query counts are
        # isolated in `estimated_legacy_duplicate_hits` for observability only.
        for q in outcomes:
            wk = _extract_wave(q.get("wave"))
            b = buckets[wk]
            st = str(q.get("status") or "")
            if st == "success":
                b["executed_queries"] += 1
                rc = int(q.get("result_count") or 0)
                b["search_results"] += rc
                if q.get("duplicate_hits") is not None:
                    b["measured_duplicate_queries"] += 1
                    b["measured_duplicate_results"] += rc
                    b["duplicate_or_existing_hits"] += max(0, int(q.get("duplicate_hits") or 0))
                elif run_res_total > 0 and run_dup_total > 0 and rc > 0:
                    b["estimated_legacy_duplicate_hits"] += round(run_dup_total * (rc / run_res_total))
            elif st == "failed":
                b["failed_queries"] += 1

    # Attribute created candidates to the exact wave recorded in their
    # discovery web_search_result/directory prospect_evidence lineage.
    # Promotion counts strictly require genuine promotion events in change_log
    # (never crm_customer_id on R5 duplicate-archived rows!).
    if run_ids:
        placeholders = ",".join("?" for _ in run_ids)
        cand_rows = list(conn.execute(
            f"""SELECT pc.id, pc.discovery_status, pc.buyer_fit
                FROM prospect_candidates pc
                WHERE pc.discovery_run_id IN ({placeholders})""",
            tuple(run_ids),
        ))
        cand_ids = [str(r["id"]) for r in cand_rows]
        wave_by_cand: dict[str, str] = {}
        real_promoted_ids: set[str] = set()
        if cand_ids:
            c_ph = ",".join("?" for _ in cand_ids)
            for ev in conn.execute(
                f"""SELECT candidate_id, raw_text FROM prospect_evidence
                    WHERE candidate_id IN ({c_ph})
                      AND evidence_type IN ('web_search_result','exhibition_directory','association_directory','public_directory','trade_directory','trade_council_directory')
                    ORDER BY id""",
                tuple(cand_ids),
            ):
                cid = str(ev["candidate_id"])
                if cid in wave_by_cand:
                    continue
                payload = NOVELTY._object(ev["raw_text"])
                if "wave" in payload:
                    wave_by_cand[cid] = _extract_wave(payload.get("wave"))
            for pr in conn.execute(
                f"""SELECT DISTINCT entity_id FROM change_log
                    WHERE entity='prospect_candidates'
                      AND field='discovery_status'
                      AND new_value='promoted_to_crm'
                      AND COALESCE(actor,'') <> 'r5_duplicate_reconcile'
                      AND entity_id IN ({c_ph})""",
                tuple(cand_ids),
            ):
                real_promoted_ids.add(str(pr["entity_id"]))
        for r in cand_rows:
            cid = str(r["id"])
            wk = wave_by_cand.get(cid, "legacy_unknown")
            b = buckets[wk]
            b["new_candidates"] += 1
            if str(r["buyer_fit"] or "") in {"target_buyer", "distributor_buyer"}:
                b["new_real_buyers"] += 1
            st = str(r["discovery_status"] or "")
            if st == "qualified":
                b["qualified_candidates"] += 1
            if st == "promoted_to_crm" and cid in real_promoted_ids:
                b["promoted_to_crm"] += 1

    for b in buckets.values():
        m_res = b["measured_duplicate_results"]
        ex = b["executed_queries"]
        b["duplicate_rate"] = round(b["duplicate_or_existing_hits"] / m_res, 4) if m_res > 0 else None
        b["duplicate_rate_source"] = "measured_per_query" if m_res > 0 else "unmeasured_legacy_only"
        b["new_buyer_per_query"] = round(b["new_real_buyers"] / ex, 4) if ex > 0 else None
    return buckets


def _dynamic_wave_order(perf: dict) -> list[int]:
    """Order waves [0, 1, 2] dynamically using recent execution share, duplicate
    rate, and new real-buyer yield. Never pins any wave permanently on top.
    """
    scored: list[tuple[float, int, int]] = []
    total_exec = sum(int((perf.get(str(w)) or {}).get("executed_queries") or 0) for w in (0, 1, 2))
    for w in (0, 1, 2):
        b = perf.get(str(w)) or {}
        ex = int(b.get("executed_queries") or 0)
        dup_rate = float(b["duplicate_rate"]) if b.get("duplicate_rate") is not None else 0.5
        # Laplace-smoothed buyer yield so zero-sample waves explore fairly
        buyer_yield = (int(b.get("new_real_buyers") or 0) + 0.5) / (ex + 2.0)
        exec_share = (ex / total_exec) if total_exec > 0 else 0.0
        # Higher score is better: reward buyer yield, penalize high duplicate
        # rate and over-concentration on one wave.
        score = (buyer_yield * 2.0) + ((1.0 - min(1.0, dup_rate)) * 0.6) - (exec_share * 0.8)
        scored.append((-score, ex, w))
    scored.sort()
    return [w for _, _, w in scored]


def _interleave_by_wave(items: list[dict], wave_order: list[int]) -> list[dict]:
    """Round-robin across waves while preferring distinct buyer_icp scenes in
    each turn so bounded 2-4 query windows cover multiple waves & scenes.
    """
    pools: dict[int, list[dict]] = {w: [] for w in wave_order}
    for q in items:
        pools.setdefault(int(q["wave"]), []).append(q)
    out: list[dict] = []
    recent_scenes: list[str] = []
    while any(pools.values()):
        round_scenes: set[str] = set()
        for w in wave_order:
            pool = pools.get(w) or []
            if not pool:
                continue
            pick_idx = 0
            # Prefer a scene not yet picked in this round (or recent 3 slots)
            for idx, cand in enumerate(pool):
                sc = cand.get("buyer_icp")
                if sc not in round_scenes and sc not in recent_scenes[-3:]:
                    pick_idx = idx
                    break
            else:
                for idx, cand in enumerate(pool):
                    if cand.get("buyer_icp") not in round_scenes:
                        pick_idx = idx
                        break
            chosen = pool.pop(pick_idx)
            out.append(chosen)
            if chosen.get("buyer_icp"):
                round_scenes.add(chosen["buyer_icp"])
                recent_scenes.append(chosen["buyer_icp"])
    return out


def plan(conn,country,seed_codes,*,limit=PDS.MAX_QUERIES_PER_RUN,as_of=None):
    products=active_catalog(conn)
    lang,label=MARKETS.get(country,("en",country))
    history=NOVELTY.recent_executed(conn,country=country,product_codes=list(seed_codes),as_of=as_of)["queries"]
    # Rotate by exact actual-query history; neither seed nor category is a search partition.
    # Wave-0 preserves primary 9-scene queries (native + English). Once a market has
    # explored >= 4 recent queries (or when an English-only market has >= 3), unlock
    # Wave-1 and Wave-2 sub-niche industrial buyer queries and dynamically interleave
    # waves inside the real bounded query window (1-4 queries/run).
    queries=[]
    wave0_threshold=3 if lang=="en" else 4
    include_extra_waves=len(history)>=wave0_threshold
    for index,(scene,english,_) in enumerate(SCENES):
        supported=compatible(products,scene)
        if not supported: continue
        anchor=supported[0]
        compat_cats=sorted({p["category"] for p in supported})
        qtype="application" if scene!="distributor" else "buyer_type"
        variants=[(0,lang,LOCALES[lang][index]+" "+label),(0,"en",english+" "+country)] if lang!="en" else [(0,"en",english+" "+country)]
        if include_extra_waves:
            local_extra=LOCAL_WAVES.get(lang)
            for w_idx,en_map in enumerate(ENGLISH_WAVES,start=1):
                if local_extra and w_idx-1<len(local_extra):
                    variants.append((w_idx,lang,local_extra[w_idx-1][index]+" "+label))
                if scene in en_map:
                    variants.append((w_idx,"en",en_map[scene]+" "+country))
        for wave,language,text in variants:
            queries.append({"query":text,"query_type":qtype,
                "country":country,"product_code":anchor["product_code"],"category":anchor["category"],
                "buyer_icp":scene,"language":language,"intent_version":VERSION,
                "compatible_categories":compat_cats,
                "retrieval_only":True,"wave":int(wave)})

    def _base_key(q):
        return (
            NOVELTY._normalized(q["query"]) in history,
            history.get(NOVELTY._normalized(q["query"]),""),
            q["language"]=="en" and lang!="en",
            next(i for i,s in enumerate(SCENES) if s[0]==q["buyer_icp"]),
            int(q["wave"]),
        )

    if include_extra_waves:
        perf = wave_performance(conn, country=country, as_of=as_of, days=14)
        wave_order = _dynamic_wave_order(perf)
        novel_q = sorted([q for q in queries if NOVELTY._normalized(q["query"]) not in history], key=_base_key)
        seen_q = sorted([q for q in queries if NOVELTY._normalized(q["query"]) in history], key=_base_key)
        ordered = _interleave_by_wave(novel_q, wave_order) + _interleave_by_wave(seen_q, wave_order)
    else:
        queries.sort(key=_base_key)
        ordered = queries
    return [dict(q) for q in ordered[:max(1,min(int(limit),PDS.MAX_QUERIES_PER_RUN))]]

def lineage(query):
    if query.get("intent_version")!=VERSION:return {}
    out={"buyer_icp":query.get("buyer_icp"),"language":query.get("language"),
            "intent_version":VERSION,"retrieval_only":True}
    if query.get("wave") in (0, 1, 2) and not isinstance(query.get("wave"), bool):
        out["wave"] = int(query["wave"])
    if query.get("lookalike_profile_id"):out["lookalike_profile_id"]=query["lookalike_profile_id"]
    return out


# Retrieval-only vocabulary. An industrial noun and a company role are needed
# to spend a bounded research slot; these do not authorize candidate promotion.
LOCAL_ROLE=("pengilang","pengedar","produttore","producent","fabricant","hersteller","fabricante","üreticisi","nhà sản xuất","ผู้ผลิต","โรงงาน","produsen","제조업체","メーカー","製造廠","مصنع","výrobce","producător","distributeur","distribuidor","distribütörü","nhà phân phối","ผู้จัดจำหน่าย","유통","商社","經銷商","موزع","dystrybutor","distributor")
LOCAL_INDUSTRY=("kompaun","getah","filem","paip","salutan","masterbatch","compound","kunststoff","kunststof","plastique","plástico","plastica","tworzyw","plastik","nhựa","พลาสติก","플라스틱","マスターバッチ","プラスチック","塑膠","色母粒","البلاستيك","ماسترباتش","plastových","plastice","caoutchouc","caucho","borracha","kauçuk","cao su","rubber","gomma","ยาง","고무","ゴム","橡膠","المطاط","film","folie","folii","フィルム","薄膜","膜","màng","ฟิล์ม","tubi","tubes","tubos","tuberías","rur","boru","ống","ท่อ","파이프","パイプ","塑膠管","أنابيب","cable","cavi","kabel","câble","cablu","สายไฟ","케이블","電線","電纜","الكابلات","coating","vernici","vernis","peinture","pintura","tintas","lakke","farb","boya","sơn","도료","塗料","دهانات","nátěr","vopsele","additivi","additifs","aditivos","additive","katkı","phụ gia","添加剤","添加劑","إضافات","geomembran","bopp","stretch","hdpe","ppr","xlpe","hffr","epdm","wpc","polyamid","poliamid","poliamida","polyolefin","polyprop","poliprop","polyethyl","polietil","granulat","regranulat","recompound","koncentrat","extrusion","extrus","extruze","extrudare","압출","컴파운드","재활용","필름","접착제","도료","전선","tái sinh","ép đùn","chống cháy","kalis api","penyemperitan")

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
    wave_48h = wave_performance(conn, as_of=now, days=2)
    wave_14d = wave_performance(conn, as_of=now, days=14)
    return {"version":VERSION,"active_catalog_count":len(active_catalog(conn)),
        "configured_scenes":[x[0] for x in SCENES],"localized_markets":len(MARKETS),
        "observed_48h":dict(counters),"successful_queries_by_scene":dict(scenes),
        "successful_queries_by_language":dict(languages),
        "wave_performance_48h":wave_48h,
        "wave_performance_14d":wave_14d,
        "no_purchase_inference":True}
