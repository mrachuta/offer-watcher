from pathlib import Path

import yaml

from offer_watcher.config import AppConfig, WatcherConfig

ROOT = Path(__file__).resolve().parents[1]
K8S = ROOT / 'deploy/k8s'


def test_manifests_are_valid_yaml_with_expected_kinds():
    expected = {
        'namespace.yaml': 'Namespace', 'configmap.yaml': 'ConfigMap',
        'example-values.yaml': 'Secret', 'deployment.yaml': 'Deployment',
        'service.yaml': 'Service', 'ingress.yaml': 'Ingress',
        'servicemonitor.yaml': 'ServiceMonitor',
    }
    for filename, kind in expected.items():
        document = yaml.safe_load((K8S / filename).read_text(encoding='utf-8'))
        assert document['kind'] == kind, filename
        assert document['apiVersion'].startswith(('v1', 'apps/', 'networking.', 'monitoring.'))
    deployment = yaml.safe_load((K8S / 'deployment.yaml').read_text(encoding='utf-8'))
    pod = deployment['spec']['template']['spec']
    assert pod['terminationGracePeriodSeconds'] >= 30
    assert pod['containers'][0]['args'] == ['serve', '--roles', 'all']
    volumes = {volume['name']: volume for volume in pod['volumes']}
    assert volumes['shm']['emptyDir']['medium'] == 'Memory'
    assert volumes['shm']['emptyDir']['sizeLimit'] == '512Mi'
    mounts = {mount['name'] for mount in pod['containers'][0]['volumeMounts']}
    assert {'config', 'watcher-data', 'shm'} <= mounts
    probe = pod['containers'][0]['livenessProbe']['httpGet']['path']
    ready = pod['containers'][0]['readinessProbe']['httpGet']['path']
    assert probe == '/healthz' and ready == '/readyz'
    secret_text = (K8S / 'example-values.yaml').read_text(encoding='utf-8')
    assert 'xoxb-CHANGE_ME' in secret_text and 'CHANGE_ME' in secret_text
    image = pod['containers'][0]['image']
    assert image == 'ghcr.io/your-org/offer-watcher:latest'
    ingress = yaml.safe_load((K8S / 'ingress.yaml').read_text(encoding='utf-8'))
    assert ingress['spec']['rules'][0]['host'] == 'offers.example.com'
    assert (K8S / 'README.md').is_file()
    kustomization = yaml.safe_load((K8S / 'kustomization.yaml').read_text(encoding='utf-8'))
    assert 'deployment.yaml' in kustomization['resources']


def test_configmap_payloads_validate_against_schema(monkeypatch):
    config = yaml.safe_load((K8S / 'configmap.yaml').read_text(encoding='utf-8'))['data']
    app = AppConfig.model_validate(yaml.safe_load(config['app.yaml']))
    assert app.litellm.base_url.startswith('https://') and app.web.port == 8000
    watcher = WatcherConfig.model_validate(yaml.safe_load(config['lego-vintage.yaml']))
    assert watcher.id == 'lego-vintage' and watcher.enabled is False
    assert watcher.domain == 'lego_vintage' and watcher.platforms['vinted'].max_detail_fetches == 16
    assert watcher.ai.step1_triage.enabled is False
    assert watcher.notifier.type == 'dry_run' and watcher.notifier.channel == '#offers'
    assert len(watcher.platforms['olx'].query) == 1 and len(watcher.platforms['vinted'].queries) == 1
    example = yaml.safe_load((K8S / 'example-values.yaml').read_text(encoding='utf-8'))['stringData']
    assert {'DATABASE_URL', 'LITELLM_API_KEY', 'SLACK_BOT_TOKEN'} <= set(example)
    assert example['DATABASE_URL'].startswith('postgresql+psycopg://')
