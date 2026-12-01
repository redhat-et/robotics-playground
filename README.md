# Robotics Playground

An interactive web application for experimenting with robot policy models (VLAs, world-action models) by connecting them to simulated or physical robots.

Part of the [Physical AI Studio](https://github.com/redhat-et/physical-ai-platform-demo).

## Development

```bash
make dev          # Start frontend + backend dev servers
make test         # Run all tests
make lint         # Run all linters
make build        # Build container images
make compose-up   # Start Podman Compose stack
make compose-down # Stop Podman Compose stack
make validate     # Validate Kustomize manifests
```

## OpenShift policy discovery trial

Discovery is opt-in. Leave `discovery` unset for the existing standalone/mock path.
This trial supports one approved root-path profile, one browser run, and synthetic
observations (`bridge.type: mock`). It does not serve Rerun or write recordings.
Full run sharing, live picker updates, and HF Catalog deployments are not part of this trial.

```yaml
bridge:
  type: mock
discovery:
  origin: https://playground.example.test
  workspace_namespace: playground-test
  workspace_deployment: robotics-playground
  projects: [playground-test-models]
  predictor_ca_file: /etc/playground/service-ca/service-ca.crt
  profile:
    template: approved-root-policy-v1
    runtime_spec_sha256: '<sha256 of the approved installed ServingRuntime spec>'
    action_type: absolute
    action_horizon: 4
```

- Configure the workspace's `policy.embodiment` to match the approved policy's
  synthetic camera and state layout. For the profile digest, use Python JSON
  serialization of the **approved** runtime `spec` with `sort_keys=True` and
  `separators=(",", ":")`, then hash the UTF-8 bytes with SHA-256. Confirm the wizard
  writes the corresponding `opendatahub.io/template-name` annotation on the resulting runtime.
- Serve the UI, API, and WebSocket on the configured HTTPS origin, behind a trusted
  login proxy that passes the authenticated OpenShift user bearer to the backend
  on HTTP and WebSocket requests. The browser must not receive the cluster bearer.
  Block direct ingress to the backend. The dashboard's existing split HTTP and
  WebSocket route is not a tested login path for this trial.
- Grant the operator `get` on the named workspace Deployment and `list` and `get`
  on InferenceServices in the onboarded projects they can use. The backend's
  ServiceAccount needs `list` on InferenceServices and `get` on the ServingRuntimes,
  predictor Deployments, and predictor Services in those namespaces. Workspace and
  model permission checks run using the operator's own identity.
- Onboard only operator-managed model namespaces for this trial. Workload, Service,
  and EndpointSlice writers in those namespaces are part of the trust boundary:
  they control where the predictor credential is presented. Mount the OpenShift
  service CA and restrict egress to the API, DNS, and approved protected predictor
  Services. Use private, authenticated Standard/RawDeployment predictors with the
  KServe HTTPS proxy port and OpenShift-issued Service certificate.

Before enabling the trial on the demo cluster, obtain approval for any cluster
writes or ArgoCD sync. Check wizard provenance and the runtime marker on an installed
deployment, verify root-path inference with a synthetic observation, and check the
protected Omni upgrade separately. Repeat discovery and selection using an identity
with workspace access but no access to the model project.

## License

Apache 2.0
