import tempfile,unittest
from pathlib import Path
from duomit.errors import DuomitError
from duomit.foundation import OrganizationContext
from duomit.workspace import LocalWorkspace
class WorkspaceTests(unittest.TestCase):
 def setUp(self):
  root=Path(__file__).resolve().parents[1]/'build'/'tmp';root.mkdir(parents=True,exist_ok=True);self.t=tempfile.TemporaryDirectory(dir=root);self.w=LocalWorkspace(Path(self.t.name)/'w.db');self.a=OrganizationContext('org','alice','alice','device','session','request','trace',1);self.b=OrganizationContext('other','bob','bob','device2','session2','request2','trace2',1)
 def tearDown(self):self.w.close();self.t.cleanup()
 def test_standalone_top_level_task_is_blocked_and_workflow_scoped_task_persists(self):
  p=self.w.create_project(self.a,'Launch')
  with self.assertRaises(DuomitError) as err:
   self.w.create_task(self.a,p,'Design','Create a design')
  self.assertEqual(err.exception.code,'WORKFLOW_REQUIRED')
  t=self.w.create_task(self.a,p,'Design','Create a design',workflow_id='wf-1')
  listed=self.w.list_tasks(self.a,p)
  self.assertEqual((listed[0]['id'],listed[0]['workflow_id']),(t,'wf-1'))
  with self.assertRaises(DuomitError):self.w.list_tasks(self.b,p)
