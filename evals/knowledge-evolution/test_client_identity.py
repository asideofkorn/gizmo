"""Client pinning checks using fictional executables; no native client invoked."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import client_identity


class ClientIdentityTests(unittest.TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.binary=Path(self.tmp.name)/'synthetic-client'
        self.binary.write_bytes(b'fictional executable');self.binary.chmod(0o700)

    def pin(self):
        with patch.object(client_identity,'binary_for',return_value=str(self.binary)),patch.object(
                client_identity.subprocess,'run',return_value=SimpleNamespace(returncode=0,stdout='synthetic 1.0\n',stderr='')) as probe:
            result=client_identity.pin('codex')
            self.assertEqual(probe.call_args.args[0],[str(self.binary.resolve()),'--version'])
            self.assertNotIn('OPENAI_API_KEY',probe.call_args.kwargs['env'])
            return result

    def test_pin_records_path_version_digest_and_verifies_without_execution(self):
        identity=self.pin()
        self.assertEqual(identity['client_binary'],str(self.binary.resolve()))
        self.assertEqual(identity['client_version'],'synthetic 1.0')
        with patch.object(client_identity.subprocess,'run',side_effect=AssertionError('verify must not execute')):
            client_identity.verify(identity)

    def test_modified_or_retargeted_binary_is_rejected(self):
        identity=self.pin();self.binary.write_bytes(b'replaced')
        with self.assertRaises(ValueError):client_identity.verify(identity)
        self.binary.unlink();replacement=self.binary.parent/'replacement';replacement.write_bytes(b'fictional executable')
        replacement.chmod(0o700);self.binary.symlink_to(replacement)
        with self.assertRaises(ValueError):client_identity.verify(identity)

    def test_empty_or_failed_probe_is_rejected(self):
        for result in (SimpleNamespace(returncode=1,stdout='no',stderr=''),SimpleNamespace(returncode=0,stdout='',stderr='')):
            with patch.object(client_identity,'binary_for',return_value=str(self.binary)),patch.object(client_identity.subprocess,'run',return_value=result):
                with self.assertRaises(ValueError):client_identity.pin('codex')


if __name__=='__main__':unittest.main()
