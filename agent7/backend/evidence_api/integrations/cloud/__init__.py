"""Read-only cloud connectors.

A connector produces *configuration observations* -- facts about how a cloud
resource is set up -- and records which permissions worked. It never produces
action evidence: a service being publicly invokable says nothing about
whether anyone invoked it.
"""
