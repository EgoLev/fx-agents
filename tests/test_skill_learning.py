"""Inactive guidance, genuine native trial runs, operator review, CAS and rollback."""
import json
import unittest

import test_skills as support
from framex_agents import skill_learning as learning, skills
from framex_agents.assistant import create_assistant
from framex_agents.runtime import run


class LearningTests(unittest.TestCase):
    setUp = support.SkillTests.setUp
    package = support.SkillTests.package

    def source(self, ending='finish'):
        task = create_assistant(self.db, 'Read the original notes', support.BINARY, self.workspace,
            fixture=[support.first({'kind': 'read', 'path': 'notes.txt'}), {'kind': ending, 'text': 'Recorded response'}])
        run(self.db, self.path, task, support.BINARY, max_actions=100)
        return task

    def propose(self, version='1.0.0', guide=None):
        return learning.propose(self.db, support.BINARY, self.source(), 'learned-brief', version, guide)

    def trials(self, version='1.0.0', select=True):
        tasks = []
        for i in range(3):
            directory = self.root / (version + '-' + str(i)); directory.mkdir()
            (directory / 'variation.txt').write_text('Distinct notes ' + str(i))
            actions = [support.first(support.use('learned-brief'))] if select else []
            actions += [{'kind': 'read', 'path': 'variation.txt'} if select else support.first({'kind': 'read', 'path': 'variation.txt'}), support.finish()]
            task = learning.trial(self.db, support.BINARY, 'learned-brief', version, 'Variation request ' + str(i), directory, fixture=actions)
            self.assertEqual(run(self.db, self.path, task, support.BINARY, max_actions=100)['status'], 'completed')
            learning.review(self.db, 'learned-brief', version, task, True, 'Authored fixture judgment; not independent evaluation.')
            tasks.append(task)
        return tasks

    def test_proposal_trial_review_activation_and_rollback_keep_pins(self):
        first = self.propose()
        self.assertEqual(first['origin'], 'trace-derived draft')
        self.assertFalse(skills.inventory(self.db)[0]['active'])
        with self.assertRaisesRegex(ValueError, 'skill promote'):
            skills.activate(self.db, 'learned-brief', '1.0.0')
        with self.assertRaises(ValueError):
            learning.promote(self.db, support.BINARY, 'learned-brief', '1.0.0', 'none', first['package']['sha256'])
        trials = self.trials()
        promoted = learning.promote(self.db, support.BINARY, 'learned-brief', '1.0.0', 'none', first['package']['sha256'])
        self.assertIn('Derived by rule', promoted['native']['proof'])
        second = self.propose('2.0.0', 'Revised prose; cannot grant any operation.')
        self.trials('2.0.0')
        with self.assertRaises(ValueError):
            learning.promote(self.db, support.BINARY, 'learned-brief', '2.0.0', 'none', second['package']['sha256'])
        learning.promote(self.db, support.BINARY, 'learned-brief', '2.0.0', first['package']['sha256'], second['package']['sha256'])
        with self.db:
            config = json.loads(self.db.execute('SELECT config FROM assistant_tasks WHERE task=?', (trials[0],)).fetchone()[0])
        self.assertEqual(config['skills']['packages'][0]['sha256'], first['package']['sha256'])
        replay = learning.promote(self.db, support.BINARY, 'learned-brief', '1.0.0', 'none', first['package']['sha256'])
        self.assertEqual(replay['current_version'], '2.0.0')
        self.assertTrue(replay['historical_replay'])
        learning.promote(self.db, support.BINARY, 'learned-brief', '1.0.0', second['package']['sha256'], first['package']['sha256'])
        self.assertEqual(skills.bind(self.db, ['learned-brief'])['packages'][0]['sha256'], first['package']['sha256'])

    def test_rejection_and_changed_evidence_cannot_activate(self):
        proposed = self.propose(); tasks = self.trials()
        learning.review(self.db, 'learned-brief', '1.0.0', tasks[0], False, 'The result does not meet the intended quality criterion.')
        with self.assertRaises(ValueError):
            learning.promote(self.db, support.BINARY, 'learned-brief', '1.0.0', 'none', proposed['package']['sha256'])
        learning.review(self.db, 'learned-brief', '1.0.0', tasks[0], True, 'Rechecked the exact stored result.')
        with self.db:
            self.db.execute("UPDATE events SET payload=? WHERE task=? AND kind='assistant_result'", ('{"status":"completed","answer":"tampered"}', tasks[1]))
        with self.assertRaises(ValueError):
            learning.promote(self.db, support.BINARY, 'learned-brief', '1.0.0', 'none', proposed['package']['sha256'])
        self.assertFalse(any(item['active'] for item in skills.inventory(self.db)))

    def test_guide_offered_but_not_selected_is_not_a_trial_success(self):
        proposed = self.propose(); self.trials(select=False)
        with self.assertRaises(ValueError):
            learning.promote(self.db, support.BINARY, 'learned-brief', '1.0.0', 'none', proposed['package']['sha256'])

    def test_failed_source_same_workspace_and_unchanged_request_are_refused(self):
        failed = self.source('blocked')
        with self.assertRaises(ValueError):
            learning.propose(self.db, support.BINARY, failed, 'no', '1.0.0')
        proposed = self.propose()
        with self.assertRaises(ValueError):
            learning.trial(self.db, support.BINARY, 'learned-brief', '1.0.0', 'Different', self.workspace, fixture=[support.first(support.finish())])
        with self.assertRaises(ValueError):
            learning.trial(self.db, support.BINARY, 'learned-brief', '1.0.0', proposed['source']['goal'], self.root, fixture=[support.first(support.finish())])


if __name__ == '__main__':
    unittest.main()
