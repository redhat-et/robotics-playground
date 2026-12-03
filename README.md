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
This trial supports approved policy profiles, one browser run, and synthetic
observations (`bridge.type: mock`). It does not serve Rerun or write recordings.
Full run sharing and selectable HF Catalog deployments are not part of this trial.
The open picker refreshes its authorized inventory every five seconds without contacting predictors.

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
- Set `backend` on a profile to `OpenPI` (default), `LeRobot`, or `vLLM-Omni`.
  If needed, add `additional_profiles` using the same fields as `profile` and
  distinct template names. Approve only profiles whose camera and state layouts
  match this workspace's embodiment. `vLLM-Omni` uses the robot realtime path;
  the other backends use the root path.
- To resolve Registry display names, configure `discovery.registry.url` with the
  HTTPS base URL of a trusted, caller-authorizing Model Registry BFF and
  `discovery.registry.namespaces` with a map from each approved registry service
  name to its namespace. Set `ca_file` if the BFF uses a private CA. Playground
  passes the operator's bearer only to that configured service; if the lookup is
  unavailable or denied, the picker uses the deployment display name. Registry
  lookups share one short request-wide budget, so a slow Registry cannot stall
  the picker. The picker shows an explicit OCI digest or a concrete version on a
  supported HTTPS S3 object URL without exposing its storage URI. It does not
  infer an object version from a mutable storage path.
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
- Predictor authentication is optional per policy. Deployments with
  `security.opendatahub.io/enable-auth: "true"` are dialed with the operator's bearer
  over TLS using the service CA and the KServe proxy port (8443). Deployments without
  it are dialed without credentials over the plain HTTP service port (80). The trusted
  endpoint validation — controller ownership, service shape, and approved profile path —
  applies to both. Prefer auth-enabled predictors for anything private: an
  unauthenticated cluster-local predictor is reachable by every pod in the cluster.
- To place the backend behind a trusted login proxy (for browser access), set
  `discovery.forwarded_token_header` (for example
  `X-Forwarded-Access-Token`). The backend then accepts the caller's token from that
  header on the catalog API and the session WebSocket, in addition to `Authorization`.
  Only set this when the backend is reachable solely through the proxy, since the
  header is trusted as-is; `Authorization` always remains accepted.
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
