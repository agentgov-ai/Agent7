"""Customer-side integrations: how evidence reaches Agent7 without the SDK.

Four integration types share one control plane:

* ``sdk``             -- the existing in-process SDK (highest fidelity).
* ``otel_collector``  -- OTLP/HTTP traces from an OpenTelemetry Collector.
                         Observe only: it can report, never block.
* ``gateway``         -- Envoy ext_authz calls Agent7 before a tool request is
                         forwarded. The only integration that can block.
* ``cloud_gcp``       -- read-only Cloud Run inventory and Admin Activity audit
                         logs. Configuration evidence, never action evidence.

Every integration authenticates with its own revocable credential, scoped to
one organization and one system, and every event it produces is stamped with
its provenance so the dashboard can say how a fact is known.
"""
