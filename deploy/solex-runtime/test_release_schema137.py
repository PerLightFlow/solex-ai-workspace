"""Exercise the daily release switch and its compensation without touching Docker."""
import importlib.util
from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

SPEC = importlib.util.spec_from_file_location(
    'release_schema137', Path(__file__).with_name('release-schema137.py'))
release = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(release)


class ImageSwitchTests(unittest.TestCase):
    def setUp(self):
        self.original = {
            name: {'Id': 'old-' + name, 'Image': 'image-old-' + name, 'State': {'Running': True},
                   'HostConfig': {'NetworkMode': 'solex'},
                   'NetworkSettings': {'Networks': {'solex': {'Aliases': [name]}}}}
            for name in release.APPS
        }
        self.containers = deepcopy(self.original)
        self.target = {name: {'ref': 'new-' + name, 'id': 'image-new-' + name, 'revision': 'a' * 40}
                       for name in release.APPS}
        for name, method in {
            'exists': self.containers.__contains__, 'inspect': lambda name: deepcopy(self.containers[name]),
            'rename': self.rename, 'action': self.action, 'clone': self.clone,
            'docker': self.network, 'wait_health': self.health, 'remove': self.remove,
        }.items():
            p = patch.object(release, name, method)
            p.start()
            self.addCleanup(p.stop)

    def rename(self, name, target):
        self.assertNotIn(target, self.containers)
        self.containers[target] = self.containers.pop(name)

    def action(self, name, verb):
        self.containers[name]['State']['Running'] = verb == 'start'

    def clone(self, old, name, image):
        self.assertNotIn(name, self.containers)
        self.containers[name] = {'Id': image, 'State': {'Running': False}}

    def network(self, method, path, data):
        networks = self.containers[data['Container']]['NetworkSettings']['Networks']
        if path.endswith('/disconnect'):
            del networks['solex']
        else:
            networks['solex'] = data['EndpointConfig']

    def health(self, name):
        self.assertTrue(self.containers[name]['State']['Running'])

    def remove(self, name):
        del self.containers[name]

    def test_success_replaces_both_images_and_removes_stopped_backups(self):
        def verify():
            for name in release.APPS:
                self.action(name, 'start')
                self.assertFalse(self.containers[name + '-before-test']['State']['Running'])

        release.switch_containers(self.original, self.target, 'test', verify)
        self.assertEqual(set(self.containers), set(release.APPS))
        self.assertTrue(all(self.containers[name]['Id'] == self.target[name]['ref'] for name in release.APPS))

    def test_bad_frontend_verification_restores_both_old_containers_and_aliases(self):
        def verify():
            self.action(release.APP, 'start')
            raise RuntimeError('frontend did not become ready')

        with self.assertRaisesRegex(RuntimeError, 'frontend did not become ready'):
            release.switch_containers(self.original, self.target, 'test', verify)
        self.assertEqual(self.containers, self.original)

    def test_publish_restores_saved_images_even_when_write_result_is_lost(self):
        self.check_failed_write(terminal_config=None, expect_pending=False)

    def test_publish_keeps_recovery_receipt_if_saved_images_were_changed_elsewhere(self):
        self.check_failed_write(terminal_config=('external-app', 'external-ui'), expect_pending=True)

    def check_failed_write(self, terminal_config, expect_pending):
        previous = {name: {'ref': 'old-' + name, 'id': self.original[name]['Image']}
                    for name in release.APPS}
        target = self.target
        with TemporaryDirectory() as temp, ExitStack() as stack:
            state = Path(temp)
            env = state / 'test.env'
            old_refs = tuple(previous[name]['ref'] for name in release.APPS)
            new_refs = tuple(target[name]['ref'] for name in release.APPS)

            def config(refs):
                return f'WEKNORA_APP_IMAGE={refs[0]}\nUNRELATED=preserve\nWEKNORA_UI_IMAGE={refs[1]}\n'

            env.write_text(config(old_refs))
            env.chmod(0o600)

            def helper(script, _state, *, readonly, image):
                before = env.read_text()
                exec(script.replace("Path('/deployment/.env')", 'Path(' + repr(str(env)) + ')'), {})
                if not readonly and before == config(old_refs) and env.read_text() == config(new_refs):
                    if terminal_config is not None:
                        env.write_text(config(terminal_config))
                    raise RuntimeError('image settings written but response lost')

            def verify_images(pair):
                if pair == previous:
                    self.assertEqual(self.containers, self.original)
                else:
                    for name in release.APPS:
                        self.assertEqual(self.containers[name]['Id'], pair[name]['ref'])

            replacements = {
                'check_schema': Mock(), 'installed_images': Mock(return_value=previous),
                'image_pair': Mock(return_value=target), 'migration_digest': Mock(return_value='same'),
                'credentials': Mock(return_value={}), 'background_identity': Mock(return_value={}),
                'authorization_records': Mock(return_value={}), 'verify_api': Mock(),
                'effective_access': Mock(return_value={}), 'verify_running_images': verify_images,
                'root_helper': helper,
            }
            for name, replacement in replacements.items():
                stack.enter_context(patch.object(release, name, replacement))
            with self.assertRaises(RuntimeError):
                release.publish(state, previous, target, 'a' * 40, Mock(), 'applied', 'same')
            self.assertEqual(self.containers, self.original)
            self.assertEqual(env.read_text(), config(terminal_config or old_refs))
            self.assertEqual((state / 'applied-pending.json').exists(), expect_pending)
            self.assertEqual((state / 'applied-failed.json').exists(), not expect_pending)

    def test_failed_second_create_also_restores_already_replaced_backend(self):
        def create(old, name, image):
            if name == release.FRONTEND:
                raise RuntimeError('frontend could not be created')
            self.clone(old, name, image)

        with patch.object(release, 'clone', create):
            with self.assertRaisesRegex(RuntimeError, 'frontend could not be created'):
                release.switch_containers(self.original, self.target, 'test',
                                          lambda: self.fail('verification should not run'))
        self.assertEqual(self.containers, self.original)
