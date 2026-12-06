"""Confirmation controls generalize across copy; input ownership still applies."""
import unittest
from unittest.mock import Mock, patch

from scripts.test_codex_auto_confirm_approval_readback import frame, load_module
from scripts.test_codex_auto_confirm_mcp_form import QUERY_FORM

GENERIC = '''Approve the requested operation?
Request: item-A
› 1. Approve once    Execute the pending operation.
  2. Cancel          Leave this request pending.
Press Return to confirm | Escape to cancel
'''
CHINESE = '''是否允许执行本次操作？
Request: item-B
  1. 取消    返回当前任务。
» 2. 允许一次    执行本次操作。
按回车确认，Esc 取消
'''


class StructuredMenuTests(unittest.TestCase):
    def setUp(self):
        self.m = load_module()
        self.trackers, self.sender = {}, Mock(return_value=True)
        self.clock = patch.object(self.m.time, 'monotonic', return_value=0.0).start()
        patch.object(self.m, 'recovery_window_is_alive', return_value=True).start()
        patch.object(self.m, 'recovery_input_busy', return_value=False).start()
        self.addCleanup(patch.stopall)

    def scan(self, text, **fields):
        return self.m.process_codex_approval_snapshots_multi(
            [frame(text, **fields)], self.trackers, self.sender)

    def test_metadata_descriptions_server_and_tool_are_not_exact_copy_rules(self):
        for status in ('(1 required, 1 unanswered)', '[required]', '(必填项未回答)', ''):
            text = QUERY_FORM.replace('(1 required unanswered)', status).replace(
                'huashu-chrome', 'new-mcp-bridge').replace('"query"', '"new_tool"').replace(
                'Run the tool and continue.', 'Execute this request now; return its result.').replace(
                'Cancel this tool call.', 'Return without executing.')
            with self.subTest(status=status):
                self.trackers.clear()
                self.assertEqual(self.scan(text), [(901, True)])

    def test_different_option_counts_order_and_split_labels_use_selected_once(self):
        forms = [GENERIC, CHINESE, GENERIC.replace('› 1. Approve once', '› 1.\n Approve once'),
                 QUERY_FORM.replace('  2. Allow for this session Run the tool and remember this choice for this session.\n', '').replace(
                     '  3. Always allow           Run the tool and remember this choice for future tool calls.\n', '').replace('  4.', '  2.')]
        for text in forms:
            with self.subTest(text=text):
                self.trackers.clear()
                self.assertEqual(self.scan(text), [(901, True)])
                self.assertFalse(self.m._terminal_draft_visible(text))

    def test_affirmative_label_and_footer_families_share_one_parser(self):
        for label in ('Allow', 'Allow once', 'Yes, proceed', 'Confirm', 'Continue', 'OK', '允许', '确定', '继续'):
            for footer in ('Enter to submit  Esc to cancel', 'Press enter to confirm or esc to cancel',
                           'Return to continue · Escape to cancel', '回车提交 / Esc 取消'):
                text = GENERIC.replace('Approve once', label).replace(
                    'Press Return to confirm | Escape to cancel', footer)
                self.trackers.clear()
                with self.subTest(label=label, footer=footer):
                    self.assertEqual(self.scan(text), [(901, True)])

    def test_selection_extent_is_not_shortened_by_description_columns(self):
        for label in ('Allow for this session', 'Allow  for this session', 'Always allow',
                      "Yes, don't ask again", 'Allow permanently', 'Cancel', 'No', '始终允许', '本会话允许'):
            text = GENERIC.replace('Approve once', label)
            with self.subTest(label=label):
                self.assertEqual(self.scan(text), [])
        self.sender.assert_not_called()

    def test_scope_continuation_cannot_hide_after_a_gap_or_line_wrap(self):
        for text in ('Allow  for the entire workspace', 'Allow\n  for this session',
                     'Allow\n  for all future tool calls', 'Allow\n  始终允许'):
            with self.subTest(text=text):
                self.trackers.clear()
                self.assertEqual(self.scan(GENERIC.replace(
                    'Approve once    Execute the pending operation.', text)), [])
        self.sender.assert_not_called()

    def test_a_live_composer_inside_the_candidate_never_borrows_its_footer(self):
        for text in (GENERIC.replace('Request: item-A\n', 'Request: item-A\n> unfinished user draft\n'),
                     GENERIC.replace('  2. Cancel', '> unfinished user draft\n  2. Cancel')):
            with self.subTest(text=text):
                self.trackers.clear()
                self.assertEqual(self.scan(text), [])
        self.sender.assert_not_called()

    def test_questionnaire_wording_cannot_borrow_continue_and_cancel_controls(self):
        for heading in ('Would you continue with Python or JavaScript?',
                        'Would you like to continue with Python or JavaScript?',
                        'Which operation would you confirm?', '请选择要继续使用的语言？'):
            text = ('Field 1/1\n' + heading + '\n> 1. Continue\n  2. Cancel\n'
                    'enter to submit  esc to cancel')
            with self.subTest(heading=heading):
                self.trackers.clear()
                self.assertEqual(self.scan(text), [])
        self.sender.assert_not_called()

    def test_confirmation_intent_comes_from_heading_not_request_arguments(self):
        text = ('Field 1/1\nWhich code should I use?\ncontext: allow execution\n'
                '> 1. Continue\n  2. Cancel\nenter to submit  esc to cancel')
        self.assertEqual(self.scan(text), [])
        self.sender.assert_not_called()

    def test_request_id_survives_independently_missing_display_fields(self):
        full = GENERIC.replace('Request: item-A\n', 'Request: item-A\nOperation: read\nTarget: tab-1\n')
        partial = full.replace('Operation: read\n', '')
        for text in (full, partial, full):
            self.scan(text)
        self.sender.assert_called_once_with(901)
        self.assertEqual(self.m._approval_request_key(full), self.m._approval_request_key(partial))
        self.assertIsNone(self.m._approval_request_key(GENERIC.replace('Request: item-A', 'Target: tab-1')))

    def test_current_controls_work_with_new_and_legacy_confirmation_headings(self):
        for heading in ('Are you sure you want to continue?',
                        'Would you like to make the following edits?',
                        'Would you like to run the following command?'):
            self.trackers.clear()
            with self.subTest(heading=heading):
                self.assertEqual(self.scan(GENERIC.replace('Approve the requested operation?', heading)), [(901, True)])

    def test_localized_field_counter_without_spaces_still_blocks_multiple_fields(self):
        self.assertEqual(self.scan('字段1/2\n' + GENERIC), [])
        self.sender.assert_not_called()

    def test_partial_or_ambiguous_controls_veto_recovery_as_well(self):
        for text in (GENERIC.replace('Press Return to confirm | Escape to cancel', ''),
                     GENERIC.replace('› 1.', '  1.'), GENERIC.replace('  2.', '› 2.'),
                     GENERIC.replace('  2.', '  3.'), GENERIC.split('  2.')[0],
                     'Field 1/2 (required)\n' + GENERIC,
                     'Field 1/1\nWhich implementation do you prefer?\n› 1. Continue\n  2. Cancel\nenter to submit  esc to cancel'):
            with self.subTest(text=text):
                self.assertEqual(self.scan(text), [])
                sender = Mock(return_value=True)
                self.m.process_codex_recovery_snapshots_multi(
                    [frame('■ Model capacity reached\n' + text)], {}, sender)
                sender.assert_not_called()
        self.sender.assert_not_called()

    def test_draft_tool_output_and_history_cannot_become_current_controls(self):
        for text in ('› pasted example\n' + GENERIC, '› 1. pasted example\n' + GENERIC,
                     '• Ran example\n' + '\n'.join('  ' + row for row in GENERIC.splitlines()),
                     GENERIC + '\n› unfinished message',
                     GENERIC + '\n• Working (2s • esc to interrupt)',
                     '› explain\n' + '\n'.join('  ' + row for row in GENERIC.splitlines())):
            with self.subTest(text=text):
                self.assertEqual(self.scan(text), [])
        self.sender.assert_not_called()

    def test_native_overlay_after_running_can_end_output_ownership(self):
        text = '• Running task\n  output\n' + '\n'.join(
            row if row.startswith('›') else '  ' + row for row in GENERIC.splitlines())
        self.assertEqual(self.scan(text), [(901, True)])

    def test_identity_uses_request_body_not_metadata_or_option_explanations(self):
        self.scan(GENERIC)
        self.scan(GENERIC.replace('Execute the pending operation.', 'Perform the requested operation now.'))
        self.sender.assert_called_once_with(901)
        other = GENERIC.replace('item-A', 'item-C')
        self.scan(other)
        self.scan(GENERIC)
        self.assertEqual(self.sender.call_count, 2)
        self.assertEqual(self.m._approval_request_key(GENERIC),
                         self.m._approval_request_key(GENERIC.replace('Execute the pending operation.', 'A new explanation.')))

    def test_anonymous_menu_keeps_episode_latch_across_reworded_descriptions(self):
        text = GENERIC.replace('Request: item-A\n', '')
        self.assertIsNone(self.m._approval_request_key(text))
        self.assertEqual(self.scan(text), [(901, True)])
        self.assertEqual(self.scan(text.replace('Execute the pending operation.', 'Another explanation.')), [])
        self.sender.assert_called_once_with(901)

    def test_existing_pane_input_and_hard_three_post_guards_apply(self):
        self.assertEqual(self.scan(GENERIC, input_ambiguous=True), [])
        with patch.object(self.m, 'recovery_input_busy', return_value=True):
            self.assertEqual(self.scan(GENERIC), [])
        for now in (0, 2, 2.25, 4.25, 4.5, 9, 9.25):
            self.clock.return_value = now
            self.scan(GENERIC)
        self.assertEqual(self.sender.call_count, 3)
        self.assertEqual(self.m.process_codex_approval_snapshots_multi(
            [frame(CHINESE), frame('› unfinished draft')], {}, self.sender), [])


if __name__ == '__main__':
    unittest.main()
