"""Common readiness semantics for the live deployment checks."""


class Drift(Exception):
    """A settled object differs from the promoted render."""


class Settling(Exception):
    """A controller is still rolling out the promoted revision."""


def require_conditions(status, generation, label, *required):
    # Conditions belong to a specific resource generation, including those
    # nested under a Gateway listener or an HTTPRoute parent.
    conditions = {c["type"]: c for c in status.get("conditions", [])}
    for key in required:
        condition = conditions.get(key, {})
        if (not condition or condition.get("observedGeneration") != generation
                or condition.get("status") == "Unknown"):
            raise Settling(f"{label} has not reported {key} for its current generation")
        if condition.get("status") != "True":
            raise Drift(f"{label} is not {key}")
