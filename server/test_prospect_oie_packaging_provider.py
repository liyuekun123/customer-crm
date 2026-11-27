import unittest
import prospect_oie_packaging_provider as P
HTML="""<div class="border-b border-gray-200 p-4 hover:bg-gray-50 transition duration-200"><h3>บริษัท ดี แอนด์ พี อินเตอร์ พลาสติก จำกัด</h3><span>โทรศัพท์: </span><span>061-5619552</span><span>อีเมล: </span><span>sales@example.co.th</span><span>บรรจุภัณฑ์พลาสติก</span><span>การผลิต</span><button @click="btnClick(11263)">รายละเอียด</button></div><div class="border-b border-gray-200 p-4 hover:bg-gray-50 transition duration-200"><h3>บริษัท กระดาษ จำกัด</h3><span>บรรจุภัณฑ์กระดาษ</span><span>การผลิต</span><button @click="btnClick(2)">รายละเอียด</button></div>"""
class OIEProviderTests(unittest.TestCase):
 def test_extracts_fields(self):
  rows=P.extract_records(HTML,source_url="https://oie.example"); self.assertEqual(len(rows),2); self.assertEqual(rows[0]["record_id"],"11263"); self.assertEqual(rows[0]["phone"],"061-5619552"); self.assertEqual(rows[0]["email"],"sales@example.co.th")
 def test_filters_before_resolution(self):
  seen=[]
  def search(q,limit):
   seen.append(q); return [{"title":"บริษัท ดี แอนด์ พี อินเตอร์ พลาสติก จำกัด","url":"https://dpplastic.example/","description":"บริษัท ดี แอนด์ พี อินเตอร์ พลาสติก จำกัด","provider":"fake"}]
  out=P.recover_source({"id":"OIE","entry_url":"https://oie.example","country":"Thailand"},identity_limit=5,fetcher=lambda _:HTML,search_fn=search,research_fn=lambda w,p:{"pages":[{"url":w,"page_type":"homepage","text":"บริษัท ดี แอนด์ พี อินเตอร์ พลาสติก จำกัด"}],"combined_text":"บริษัท ดี แอนด์ พี อินเตอร์ พลาสติก จำกัด","emails":[]})
  self.assertEqual(out["eligible_count"],1); self.assertEqual(len(out["resolutions"]),1); self.assertTrue(seen)
