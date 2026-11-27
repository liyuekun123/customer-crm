import unittest

import prospect_research_evidence_v2 as VERIFY


class OriginalSourceTests(unittest.TestCase):
    def test_exact_official_quote_is_accepted(self):
        rows=[{'dimension':'business','claim':'Masterbatch producer',
               'source_url':'https://buyer.example/products',
               'excerpt':'We manufacture polymer masterbatch for film extrusion.'}]
        out=VERIFY.verify('buyer.example',rows,
            fetcher=lambda url:'<html><body>We manufacture polymer masterbatch for film extrusion.</body></html>',
            dns_checker=lambda host: None)
        self.assertEqual(out['verified_count'],1)

    def test_paraphrase_or_unrelated_domain_cannot_be_verified(self):
        rows=[{'source_url':'https://buyer.example/products',
               'excerpt':'We are definitely major purchasers of stabilizers'},
              {'source_url':'https://other.example/products',
               'excerpt':'We manufacture polymer masterbatch for film extrusion.'}]
        out=VERIFY.verify('buyer.example',rows,
            fetcher=lambda url:'<html><body>We manufacture polymer masterbatch for film extrusion.</body></html>',
            dns_checker=lambda host: None)
        self.assertEqual(out['verified_count'],0)
        self.assertEqual(out['checked'],2)

    def test_localhost_credential_and_ip_urls_rejected_without_fetch(self):
        urls=['https://127.0.0.1/admin','https://user:pass@buyer.example',
              'https://buyer.example:8443/private','http://buyer.example']
        rows=[{'source_url':x,'excerpt':'We manufacture polymer masterbatch for film extrusion.'}
              for x in urls]
        out=VERIFY.verify('buyer.example',rows,
            fetcher=lambda url: self.fail('must not fetch unsafe URL'),
            dns_checker=lambda host: self.fail('must not resolve unsafe URL'))
        self.assertEqual(out['verified_count'],0)
        self.assertEqual(out['checked'],4)

    def test_external_source_is_corroboration_not_first_party_or_purchase_proof(self):
        quote='Synthetic Polymer Ltd is listed as a producer of polymer compounds.'
        rows=[{'dimension':'business','claim':'Historical directory category',
               'source_url':'https://trade-association.example/members',
               'excerpt':quote}]
        out=VERIFY.verify_secondary('Synthetic Polymer Ltd','synthetic.example',rows,
                fetcher=lambda url:'<html><body>'+quote+'</body></html>',
                dns_checker=lambda host: None)
        self.assertEqual(out['verified_count'],1)
        self.assertEqual(out['verified'][0]['verification'],
                         'independent_public_page_exact_quote')
        self.assertFalse(out['verified'][0]['buyer_purchase_proven'])
        self.assertEqual(VERIFY.verify('synthetic.example',rows,
                fetcher=lambda url:self.fail('not first party'),
                dns_checker=lambda host:None)['verified_count'],0)

    def test_external_source_requires_exact_company_and_safe_url(self):
        rows=[{'dimension':'business',
               'source_url':'https://other.example/page',
               'excerpt':'Unrelated Polymer Ltd is a distributor of additives.'},
              {'dimension':'business','source_url':'https://127.0.0.1/page',
               'excerpt':'Synthetic Polymer Ltd is an importer of additives.'}]
        out=VERIFY.verify_secondary('Synthetic Polymer Ltd','synthetic.example',rows,
            fetcher=lambda url:self.fail('bad external source should never fetch'),
            dns_checker=lambda host:self.fail('bad external source should never resolve'))
        self.assertEqual(out['verified_count'],0)


if __name__=='__main__':
    unittest.main()
