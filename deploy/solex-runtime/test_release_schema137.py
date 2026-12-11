"""Exercise the daily release switch and its compensation without touching Docker."""
import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch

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
        from copy import deepcopy
        self.containers = deepcopy(self.original)
        self.target = {name: {'ref': 'new-' + name} for name in release.APPS}
        for name, method in {
            'exists': self.containers.__contains__, 'inspect': self.containers.__getitem__,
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
