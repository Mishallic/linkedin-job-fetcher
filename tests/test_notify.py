"""Email and WhatsApp texts (notify.py): jobs from the boards and sites name their source."""

import unittest

import notify

JOBS = [
    {"job_id": "1", "title": "Data Analyst", "company": "Umbrella", "location": "EMEA", "url": "https://wwr/1",
     "search": "Remote job boards", "source": "We Work Remotely"},
    {"job_id": "2", "title": "Software Engineer", "company": "Acme", "location": "Dubai", "url": "https://li/2",
     "search": "software engineer @ Dubai", "source": "LinkedIn"},
]


class NotifyTest(unittest.TestCase):
    def test_whatsapp_names_the_source_of_board_jobs(self):
        text = notify.build_whatsapp_text(JOBS)
        self.assertTrue(text.startswith("*2 new jobs*"))
        self.assertIn("Data Analyst @ Umbrella (via We Work Remotely)", text)
        self.assertIn("Software Engineer @ Acme\n", text)

    def test_email_names_the_source_of_board_jobs(self):
        msg = notify.build_email({"smtp_user": "me@example.com", "email_to": "me@example.com"}, JOBS)
        self.assertEqual(msg["Subject"], "2 new jobs: Remote job boards, software engineer @ Dubai")
        self.assertIn("(via We Work Remotely)", msg.get_body(("plain",)).get_content())
        self.assertIn("(via We Work Remotely)", msg.get_body(("html",)).get_content())


if __name__ == "__main__":
    unittest.main()
