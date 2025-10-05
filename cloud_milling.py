import http.server
import webbrowser
import urllib.parse
import urllib.request
import json
import time
import threading
import os
import sys
import uuid

# -----------------------------------------------------------------------------
# Inline TS script for CAM milling workflow
# -----------------------------------------------------------------------------
script = """
import { adsk } from "@adsk/fas";

interface Params {
  hubId?: string;
  fileURN: string;
  postVendor?: string;
  postCapability?: string;
}

function run() {
  const params: Params = JSON.parse(adsk.parameters);
  const app = adsk.core.Application.get();
  const ui = app.userInterface;
  if (params.hubId) app.data.activeHub = app.data.dataHubs.itemById(params.hubId)!;

  // Open the document by URN
  const dataFile = app.data.findFileById(params.fileURN)!;
  const doc = app.documents.open(dataFile, true);

  // Switch to CAM workspace
  ui.workspaces.itemById('CAMEnvironment')!.activate();
  const cam = doc.products.itemByProductType('CAMProductType') as adsk.cam.CAM;

  // Get the first body from the design
  const body = doc.design!.rootComponent.bRepBodies.item(0);

  // Create a basic milling setup
  const setup = cam.setups.add(cam.setups.createInput(adsk.cam.OperationTypes.MillingOperation));
  setup.models = [body];
  setup.name = 'Automated CAM Setup';
  setup.stockMode = adsk.cam.SetupStockModes.RelativeBoxStock;
  setup.parameters.itemByName('job_stockOffsetTop').expression = '2 mm';
  setup.parameters.itemByName('job_stockOffsetSides').expression = '0 mm';
  setup.parameters.itemByName('wcs_origin_boxPoint').value.value = 'top 1';

  // Select tools from library
  const lm = adsk.cam.CAMManager.get().libraryManager;
  const toolLib = lm.toolLibraries.toolLibraryAtURL(
    adsk.core.URL.create('systemlibraryroot://Samples/Milling Tools (Metric).json')
  );
  let faceTool: adsk.cam.Tool | null = null;
  let bullTool: adsk.cam.Tool | null = null;
  for (const t of toolLib) {
    const type = t.parameters.itemByName('tool_type').value.value;
    if (!faceTool && type === 'face mill') faceTool = t;
    if (!bullTool && type === 'bull nose end mill') {
      const d = t.parameters.itemByName('tool_diameter').value.value;
      if (d >= 10 && d < 14) bullTool = t;
    }
    if (faceTool && bullTool) break;
  }
  if (!faceTool || !bullTool) throw new Error('Tools not found');

  // Add face milling operation
  const faceInput = setup.operations.createInput('face');
  faceInput.tool = faceTool;
  faceInput.displayName = 'Face Operation';
  faceInput.parameters.itemByName('tolerance').expression = '0.01 mm';
  faceInput.parameters.itemByName('stepover').expression = '0.75 * tool_diameter';
  faceInput.parameters.itemByName('direction').expression = "'climb'";
  const faceOp = setup.operations.add(faceInput);

  // Add adaptive roughing operation
  const adaptInput = setup.operations.createInput('adaptive');
  adaptInput.tool = bullTool;
  adaptInput.displayName = 'Adaptive Roughing';
  adaptInput.parameters.itemByName('tolerance').expression = '0.1 mm';
  adaptInput.parameters.itemByName('maximumStepdown').expression = '5 mm';
  adaptInput.parameters.itemByName('fineStepdown').expression = '0.25 * maximumStepdown';
  adaptInput.parameters.itemByName('flatAreaMachining').expression = 'false';
  const adaptOp = setup.operations.add(adaptInput);

  // Generate toolpaths
  cam.generateToolpath(faceOp);
  const future = cam.generateToolpath(adaptOp);
  while (!future.isGenerationCompleted) adsk.doEvents();

  // Import and apply post-processor
  const postLib = lm.postLibrary;
  const query = postLib.createQuery(adsk.cam.LibraryLocations.Fusion360LibraryLocation);
  query.vendor = params.postVendor || 'Autodesk';
  query.capability = adsk.cam.PostCapabilities.Milling;
  const configs = query.execute();
  const cfg = configs.find(c => c.description === 'XYZ');
  if (!cfg) throw new Error('XYZ post not found');
  const url = postLib.importPostConfiguration(cfg, adsk.core.URL.create('user://'), 'XYZ.cps');
  const postCfg = postLib.postConfigurationAtURL(url);

  const ncIn = cam.ncPrograms.createInput();
  ncIn.displayName = 'NC Program';
  ncIn.operations = [faceOp, adaptOp];
  const ncProg = cam.ncPrograms.add(ncIn);
  ncProg.postConfiguration = postCfg;
  ncProg.postParameters.itemByName('builtin_tolerance').value.value = 0.01;
  ncProg.updatePostParameters(ncProg.postParameters);

  // Post-process and notify user
  ncProg.postProcess(adsk.cam.NCProgramPostProcessOptions.create());
  ui.messageBox('G-code written to temporary folder');
}

try { run(); } catch (e) { adsk.core.Application.get().userInterface.messageBox(`Error: ${e}`); }
"""

# -----------------------------------------------------------------------------
# OAuth helper (2-legged token)
# -----------------------------------------------------------------------------
def authenticate(client_id, client_secret):
    url = 'https://developer.api.autodesk.com/authentication/v2/token'
    data = urllib.parse.urlencode({
        'grant_type': 'client_credentials',
        'client_id': client_id,
        'client_secret': client_secret,
        'scope': 'data:read data:write code:all'
    }).encode()
    req = urllib.request.Request(url, data=data, headers={'Content-Type': 'application/x-www-form-urlencoded'})
    resp = urllib.request.urlopen(req)
    return json.load(resp)['access_token']

# -----------------------------------------------------------------------------
# Data Management: prepare project & upload file
# -----------------------------------------------------------------------------
def prepare_project(pat, two_legged_token):
    # Submit TS script to get/create Default Project
    setup_script = r"""
import { adsk } from "@adsk/fas";
function run() {
  const app = adsk.core.Application.get();
  const hub = app.data.activeHub;
  const projects = hub.dataProjects;
  let proj = null;
  for (let i = 0; i < projects.count; i++) {
    if (projects.item(i).name === 'Default Project') { proj = projects.item(i); break; }
  }
  if (!proj) proj = projects.add('Default Project');
  const folder = proj.rootFolder;
  adsk.result = JSON.stringify({ projectId: proj.id, folderId: folder.id });
}
run();
"""
    wid = submit_workitem('Fusion.ScriptJob+Latest', setup_script, {}, two_legged_token, pat)
    wait_for_completion(wid, two_legged_token)
    # Retrieve projectId & folderId from DA report (user should implement HTTP GET here)
    project_id = os.getenv('DA_PROJECT_ID')
    folder_id = os.getenv('DA_FOLDER_ID')
    return project_id, folder_id


def upload_file_to_project(local_path, project_id, folder_id, two_legged_token, three_legged_token):
    """
    Upload a local file to a Forge Data Management project and return its URN.
    """
    # Prepare file name
    file_name = os.path.basename(local_path)

    # === 1. Create a storage location ===
    storage_url = f'https://developer.api.autodesk.com/data/v1/projects/{project_id}/storage'
    payload = {
        "jsonapi": {"version": "1.0"},
        "data": {
            "type": "objects",
            "attributes": {
                "displayName": file_name
            },
            "relationships": {
                "target": {
                    "data": {
                        "type": "folders",
                        "id": folder_id
                    }
                }
            }
        }
    }
    headers = {
        'Content-Type': 'application/vnd.api+json',
        'Accept': 'application/vnd.api+json',
        'Authorization': f'Bearer {two_legged_token}'
    }
    req = urllib.request.Request(storage_url, data=json.dumps(payload).encode('utf-8'), headers=headers, method='POST')
    try:
        with urllib.request.urlopen(req) as resp:
            data = json.load(resp)
    except urllib.error.HTTPError as e:
        error_body = e.read().decode()
        print(f"❌ Failed to create storage location: {e.code} {error_body}")
        raise

    # Extract the storage object ID (this is the OSS object key)
    storage_id = data['data']['id']

    # === 2. Upload the file via OSS S3 PUT ===
    # Request a signed URL for upload
    oss_url = f'https://developer.api.autodesk.com/oss/v2/buckets/wip.dm.prod/objects/{storage_id}/signeds3upload'
    req = urllib.request.Request(oss_url, headers={'Authorization': f'Bearer {three_legged_token}'}, method='GET')
    try:
        with urllib.request.urlopen(req) as resp:
            oss_data = json.load(resp)
    except urllib.error.HTTPError as e:
        error_body = e.read().decode()
        print(f"❌ Failed to get signed upload URL: {e.code} {error_body}")
        raise
    upload_url = oss_data['urls'][0]

    # Perform the upload
    with open(local_path, 'rb') as f:
        file_bytes = f.read()
    upload_req = urllib.request.Request(upload_url, data=file_bytes, method='PUT')
    try:
        urllib.request.urlopen(upload_req)
    except urllib.error.HTTPError as e:
        print(f"❌ Failed to upload file to OSS: {e.code} {e.read().decode()}")
        raise

    # === 3. Finalize the upload ===
    finalize_url = oss_url
    finalize_payload = {'uploadKey': oss_data['uploadKey']}
    finalize_req = urllib.request.Request(finalize_url, data=json.dumps(finalize_payload).encode('utf-8'), headers={'Authorization': f'Bearer {three_legged_token}', 'Content-Type': 'application/json'}, method='POST')
    try:
        urllib.request.urlopen(finalize_req)
    except urllib.error.HTTPError as e:
        print(f"❌ Failed to finalize upload: {e.code} {e.read().decode()}")
        raise

    # === 4. Create the first version of the item ===
    create_version_url = f'https://developer.api.autodesk.com/data/v1/projects/{project_id}/items'
    version_payload = {
        "jsonapi": {"version": "1.0"},
        "data": {
            "type": "items",
            "attributes": {"displayName": file_name},
            "relationships": {
                "tip": {"data": {"type": "versions", "id": "1"}},
                "parent": {"data": {"type": "folders", "id": folder_id}}
            }
        },
        "included": [{
            "type": "versions",
            "id": "1",
            "attributes": {"name": file_name},
            "relationships": {"storage": {"data": {"type": "objects", "id": storage_id}}}
        }]
    }
    headers = {
        'Content-Type': 'application/vnd.api+json',
        'Accept': 'application/vnd.api+json',
        'Authorization': f'Bearer {two_legged_token}'
    }
    create_req = urllib.request.Request(create_version_url, data=json.dumps(version_payload).encode('utf-8'), headers=headers, method='POST')
    try:
        with urllib.request.urlopen(create_req) as resp:
            ver_data = json.load(resp)
    except urllib.error.HTTPError as e:
        print(f"❌ Failed to create first version: {e.code} {e.read().decode()}")
        raise

    # The new URN for the file is in ver_data['data']['id']
    new_urn = ver_data['data']['id']
    print(f"✅ Uploaded and created version: {new_urn}")
    return new_urn

# -----------------------------------------------------------------------------
# DA WorkItem helpers
# -----------------------------------------------------------------------------
def submit_workitem(activity_id, task_script, parameters, two_legged_token, three_legged_token):
    url = 'https://developer.api.autodesk.com/da/us-east/v3/workitems'
    body = {
        'activityId': activity_id,
        'arguments': {
            'TaskScript': task_script,
            'TaskParameters': json.dumps(parameters),
            'PersonalAccessToken': three_legged_token
        }
    }
    req = urllib.request.Request(url, json.dumps(body).encode(), headers={
        'Authorization':f'Bearer {two_legged_token}',
        'Content-Type':'application/json'
    })
    resp = urllib.request.urlopen(req)
    return json.load(resp)['id']


def get_workitem_status(wid, token):
    url = f'https://developer.api.autodesk.com/da/us-east/v3/workitems/{wid}'
    req = urllib.request.Request(url, headers={'Authorization':f'Bearer {token}'})
    return json.load(urllib.request.urlopen(req))

def wait_for_completion(wid, token):
    while True:
        st = get_workitem_status(wid, token)['status']
        if st == 'success': return
        if st.startswith('failed') or st == 'cancelled': raise RuntimeError(st)
        time.sleep(2)

# -----------------------------------------------------------------------------
# Main: CLI accepts local file and credentials JSON
# -----------------------------------------------------------------------------
def main():
    if len(sys.argv) < 3:
        print('Usage: python cloud_milling.py <local_file> <credentials.json>')
        sys.exit(1)
    local_file = sys.argv[1]
    cred_path = sys.argv[2]

    # Load credentials
    with open(cred_path, 'r') as f:
        creds = json.load(f)
    client_id = creds['client_id']
    client_secret = creds['client_secret']
    pat = creds.get('personal_access_token') or os.getenv('FORGE_PAT')
    if not pat:
        print('Error: personal_access_token missing in credentials.json or FORGE_PAT env')
        sys.exit(1)

    # Authenticate
    two_token = authenticate(client_id, client_secret)

    # Prepare project & upload file
    project_id, folder_id = prepare_project(pat, two_token)
    urn = upload_file_to_project(local_file, project_id, folder_id, two_token, pat)
    print('Uploaded file URN:', urn)

    # Run CAM milling workitem
    wid = submit_workitem('Fusion.ScriptJob+Latest', script, {'fileURN': urn}, two_token, pat)
    print('Workitem submitted:', wid)
    wait_for_completion(wid, two_token)
    print('CAM milling job completed.')

if __name__ == '__main__':
    main()
