import io
import json
import unittest
import zipfile
from unittest.mock import patch

import update_test_times as stats


def archive(data, name='durations-1.json'):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w') as bundle:
        bundle.writestr(name, json.dumps(data))
    return stream.getvalue()


def declared(unit=3, controllers=2):
    names = [f'api-unit-durations-{i}-of-{unit}' for i in range(1, unit + 1)]
    names += [f'api-controllers-durations-{i}-of-{controllers}' for i in range(1, controllers + 1)]
    return [{'id': i, 'name': name, 'expired': False} for i, name in enumerate(names, 1)]


class TimingTests(unittest.TestCase):
    def test_only_known_json_member_is_read(self):
        self.assertEqual(stats.read_observation(archive({'api/tests/test_a.py': 2}), 1), {'api/tests/test_a.py': 2})
        for name in ('../durations-1.json', 'script.py'):
            with self.assertRaises(ValueError):
                stats.read_observation(archive({'api/tests/test_a.py': 2}, name), 1)

    def test_invalid_observations_are_rejected(self):
        for value in (-1, float('nan'), float('inf'), True, '2'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                stats.read_observation(archive({'api/tests/test_a.py': value}), 1)
        for data in ([], {}, {'../file.py': 1}):
            with self.subTest(data=data), self.assertRaises(ValueError):
                stats.read_observation(archive(data), 1)

    def test_average_prunes_deleted_files_and_handles_new_files(self):
        samples = [({}, {'a': 10, 'new': 2}), ({}, {'a': 20, 'deleted': 99})]
        self.assertEqual(stats.average_samples(samples), {'a': 15, 'new': 2})
        self.assertEqual(stats.average_samples([]), {})

    def test_missing_or_expired_shard_does_not_publish_partial_data(self):
        for artifacts in ([], [{'id': 1, 'name': 'api-unit-durations-1', 'expired': False}],
                          [{'id': 1, 'name': 'api-unit-durations-1', 'expired': True}]):
            with patch.object(stats, 'api', return_value={'artifacts': artifacts}), patch.object(stats.subprocess, 'check_output') as download:
                self.assertIsNone(stats.run_observation(123))
                download.assert_not_called()

    def test_logical_parts_are_summed_using_latest_artifacts(self):
        artifacts = [{'id': i, 'name': f'api-unit-durations-{s}', 'expired': False}
                     for i, s in ((1, 1), (2, 1), (3, 2))]
        with patch.object(stats, 'api', return_value={'artifacts': artifacts}), patch.object(
            stats.subprocess, 'check_output', side_effect=[archive({'api/test.py': 2}), archive({'api/test.py': 3}, 'durations-2.json')]
        ) as download:
            self.assertEqual(stats.run_observation(123), {'api/test.py': 5})
            self.assertIn('/artifacts/2/zip', download.call_args_list[0].args[0][-1])

    def test_declared_shards_of_both_suites_are_combined(self):
        observations = [
            archive({'api/test.py': 2}),
            archive({'api/test.py': 3}, 'durations-2.json'),
            archive({'api/tests/unit_tests/controllers/test_route.py': 7}),
        ]
        with patch.object(stats, 'api', return_value={'artifacts': declared(2, 1)}), patch.object(
            stats.subprocess, 'check_output', side_effect=observations
        ):
            self.assertEqual(stats.run_observation(123), {
                'api/test.py': 5, 'api/tests/unit_tests/controllers/test_route.py': 7,
            })

    def test_any_missing_or_expired_declared_shard_rejects_the_whole_run(self):
        for index, artifact in enumerate(declared()):
            rest = [other for other in declared() if other != artifact]
            for artifacts in (rest, rest + [{**artifact, 'expired': True}]):
                with self.subTest(index=index, count=len(artifacts)), patch.object(
                    stats, 'api', return_value={'artifacts': artifacts}
                ), patch.object(stats.subprocess, 'check_output') as download:
                    self.assertIsNone(stats.run_observation(123))
                    download.assert_not_called()

    def test_inconsistent_or_invalid_layouts_are_not_accepted(self):
        controllers = ['controllers-durations-1-of-1']
        names = [
            ['unit-durations-1-of-1'],
            controllers,
            controllers + ['unit-durations-1', 'unit-durations-2'],
            controllers + ['unit-durations-1-of-2', 'unit-durations-2-of-3', 'unit-durations-3-of-3'],
            controllers + ['unit-durations-1-of-2', 'unit-durations-3-of-2'],
            controllers + ['unit-durations-0-of-2', 'unit-durations-1-of-2'],
            controllers + ['unit-durations-1-of-0'],
            controllers + ['unit-durations-01-of-1'],
            controllers + ['unit-durations-1-of-999999999999'],
            controllers + ['unit-durations-1-of-1', 'unit-durations-broken'],
            controllers + ['unit-durations-1-of-1', 'other-durations-1-of-1'],
            ['unit-durations-1', 'unit-durations-2', 'unit-durations-3'],
        ]
        for suffixes in names:
            artifacts = [
                {'id': i, 'name': f'api-{suffix}', 'expired': False} for i, suffix in enumerate(suffixes)
            ]
            with self.subTest(suffixes=suffixes):
                self.assertIsNone(stats.complete_timing_artifacts(artifacts))

    def test_each_suite_has_its_own_shard_count(self):
        for unit, controllers in ((1, 1), (3, 3), (2, 4)):
            artifacts = declared(unit, controllers)
            unrelated = {'id': 99, 'name': 'api-test-plan', 'expired': False}
            with self.subTest(unit=unit, controllers=controllers):
                selected = stats.complete_timing_artifacts([unrelated, *reversed(artifacts)])
                self.assertCountEqual([artifact['name'] for _, artifact in selected], [a['name'] for a in artifacts])

    def test_newest_artifact_is_required_even_when_expired(self):
        old, controllers = declared(1, 1)
        newest = {**old, 'id': 99}
        self.assertIn((1, newest), stats.complete_timing_artifacts([newest, old, controllers]))
        self.assertIsNone(stats.complete_timing_artifacts([old, controllers, {**newest, 'expired': True}]))

    def test_only_merged_prs_with_complete_runs_are_sampled(self):
        prs = [{'number': 1, 'merged_at': None, 'head': {'sha': 'unmerged'}},
               {'number': 2, 'merged_at': '2026-09-20', 'merge_commit_sha': 'merge', 'head': {'sha': 'merged'}}]
        def fake_api(path):
            if path.startswith('pulls?'):
                return prs
            if 'event=merge_group' in path:
                self.assertIn('head_sha=merge&', path)
                return {'workflow_runs': []}
            self.assertIn('head_sha=merged', path)
            self.assertIn('status=success', path)
            return {'workflow_runs': [
                {'id': 10, 'head_sha': 'merged', 'run_started_at': '2026-09-20T01:00:00Z'},
                {'id': 9, 'head_sha': 'merged', 'run_started_at': '2026-09-20T00:00:00Z'},
            ]}
        with patch.object(stats, 'api', side_effect=fake_api), patch.object(stats, 'run_observation', side_effect=[None, {'api/test.py': 3}]):
            samples = stats.recent_samples()
        self.assertEqual(len(samples), 1)
        self.assertEqual(samples[0][0]['pull_request'], 2)
        self.assertEqual(samples[0][0]['run_id'], 9)
        self.assertEqual(samples[0][0]['event'], 'pull_request')

    def test_merge_group_matching_merged_commit_is_preferred(self):
        pr = {'number': 1, 'merged_at': '2026-09-20', 'merge_commit_sha': 'merge', 'head': {'sha': 'head'}}
        runs = [
            {'id': 1, 'head_sha': 'merge', 'run_started_at': '2026-09-19T00:00:00Z'},
            {'id': 2, 'head_sha': 'merge', 'run_started_at': '2026-09-20T00:00:00Z'},
        ]
        with patch.object(stats, 'api', return_value={'workflow_runs': runs}) as request, patch.object(
            stats, 'run_observation', return_value={'api/test.py': 2}
        ) as observation:
            sample = stats.pr_sample(pr)
        request.assert_called_once()
        self.assertIn('head_sha=merge&status=success&event=merge_group', request.call_args.args[0])
        observation.assert_called_once_with(2)
        self.assertEqual(sample[0]['event'], 'merge_group')
        self.assertEqual(sample[0]['run_started_at'], '2026-09-20T00:00:00Z')

    def test_incomplete_merge_group_falls_back_to_pr_head(self):
        pr = {'number': 1, 'merged_at': '2026-09-20', 'merge_commit_sha': 'merge', 'head': {'sha': 'head'}}
        with patch.object(stats, 'api', side_effect=[
            {'workflow_runs': [{'id': 2, 'head_sha': 'merge', 'run_started_at': '2026-09-20T00:00:00Z'}]},
            {'workflow_runs': [{'id': 1, 'head_sha': 'head', 'run_started_at': '2026-09-19T00:00:00Z'}]},
        ]), patch.object(stats, 'run_observation', side_effect=[None, {'api/test.py': 3}]):
            sample = stats.pr_sample(pr)
        self.assertEqual(sample[0]['run_id'], 1)
        self.assertEqual(sample[0]['event'], 'pull_request')

    def test_run_time_controls_latest_file_set_and_duplicate_runs_are_not_counted(self):
        prs = [
            {'number': 1, 'merged_at': '2026-09-22'},
            {'number': 2, 'merged_at': '2026-09-21'},
            {'number': 3, 'merged_at': '2026-09-20'},
        ]
        older = ({'run_id': 1, 'run_started_at': '2026-09-18T00:00:00Z'}, {'a': 10, 'deleted': 99})
        newer = ({'run_id': 2, 'run_started_at': '2026-09-19T00:00:00Z'}, {'a': 20, 'new': 2})
        with patch.object(stats, 'api', return_value=prs), patch.object(
            stats, 'pr_sample', side_effect=[older, older, newer]
        ):
            samples = stats.recent_samples(limit=2)
        self.assertEqual([meta['run_id'] for meta, _ in samples], [2, 1])
        self.assertEqual(stats.average_samples(samples), {'a': 15, 'new': 2})


if __name__ == '__main__':
    unittest.main()
