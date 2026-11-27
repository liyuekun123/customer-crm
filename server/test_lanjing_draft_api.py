"""Offline ASGI route tests. No production app, database or mail workers."""
import unittest
from unittest.mock import patch
from fastapi import FastAPI
from fastapi.testclient import TestClient
from router_lanjing import router

class DraftAPITests(unittest.TestCase):
 def setUp(self):
  app=FastAPI();app.include_router(router)
  self.client=TestClient(app)
  self.payload={'customer_id':'CUS-0001','recipient':'buyer@example.com','subject':'Intro',
                'body':'Hello from Qingdao Lanjing Chemical'}
 def test_nonloopback_blocked(self):
  response=self.client.post('/api/lanjing/first-touch-drafts',json=self.payload)
  self.assertEqual(response.status_code,403)
  response=self.client.post('/api/lanjing/first-touch-drafts/LJD-x/review')
  self.assertEqual(response.status_code,403)
 def test_save_and_review_routes_offline(self):
  with patch('router_lanjing._require_gateway'), patch('lanjing_draft_service.save',return_value={'id':'LJD-1','status':'draft','queued':False,'sent':False}) as save:
   response=self.client.post('/api/lanjing/first-touch-drafts',json=self.payload)
   self.assertEqual(response.status_code,200)
   self.assertFalse(response.json()['queued']);save.assert_called_once()
  with patch('router_lanjing._require_gateway'), patch('lanjing_draft_service.review',return_value={'id':'LJD-1','status':'reviewed','queued':False,'sent':False}) as review:
   response=self.client.post('/api/lanjing/first-touch-drafts/LJD-1/review')
   self.assertEqual(response.status_code,200)
   self.assertFalse(response.json()['sent']);review.assert_called_once_with('LJD-1')
 def test_invalid_payload_is_rejected(self):
  with patch('router_lanjing._require_gateway'):
   response=self.client.post('/api/lanjing/first-touch-drafts',json={'customer_id':'CUS-1'})
   self.assertEqual(response.status_code,422)
if __name__=='__main__':unittest.main()
