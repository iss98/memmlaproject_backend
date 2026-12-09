"""Factor order retained from the MCCBA interview design."""

from .models import Factor

FACTOR_ORDER = [Factor.PLANNING, Factor.MONITORING, Factor.DEBUGGING, Factor.EVALUATION,
                Factor.DECLARATIVE, Factor.PROCEDURAL, Factor.CONDITIONAL]
