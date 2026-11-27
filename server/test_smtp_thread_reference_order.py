import unittest
import email_reply_builder as THREAD


class SMTPThreadReferenceOrderTests(unittest.TestCase):
    def test_parent_always_last_even_if_imported_references_contain_it(self):
        parent,refs=THREAD.reply_thread_fields({"message_id":"<latest@example.invalid>","references_json":'["<root@example.invalid>","<latest@example.invalid>","<middle@example.invalid>","<root@example.invalid>"]'})
        self.assertEqual(parent,"<latest@example.invalid>")
        self.assertEqual(refs,["<root@example.invalid>","<middle@example.invalid>","<latest@example.invalid>"])

    def test_missing_parent_keeps_unique_ancestry(self):
        parent,refs=THREAD.reply_thread_fields({"message_id":"","references_json":'["<root@example.invalid>","<root@example.invalid>"]'})
        self.assertEqual(parent,"")
        self.assertEqual(refs,["<root@example.invalid>"])

    def test_normal_chain_unchanged(self):
        parent,refs=THREAD.reply_thread_fields({"message_id":"<child@example.invalid>","references_json":'["<root@example.invalid>"]'})
        self.assertEqual((parent,refs),("<child@example.invalid>",["<root@example.invalid>","<child@example.invalid>"]))

if __name__=='__main__':unittest.main()
