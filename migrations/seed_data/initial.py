"""Frozen reference rows for revision 0002."""

from uuid import UUID

REGIONS = [
    {"name": "Andalucia", "ine_community_code": "01"},
    {"name": "Catalunya", "ine_community_code": "09"},
    {"name": "Valencia", "ine_community_code": "10"},
    {"name": "Galicia", "ine_community_code": "12"},
    {"name": "Madrid", "ine_community_code": "13"},
    {"name": "Pais Vasco", "ine_community_code": "16"},
]

SECTORS = [
    {"nace_code": "C", "name": "Manufacturing"},
    {"nace_code": "F", "name": "Construction"},
    {"nace_code": "G", "name": "Wholesale and retail trade"},
    {"nace_code": "K", "name": "Telecommunications and information technology"},
    {"nace_code": "N", "name": "Professional, scientific and technical activities"},
]

MODEL = {"name": "Working capital risk", "family": "heuristic"}

VERSION = {
    "version": UUID("01a28607-4fe5-7155-bc94-3bc911114feb"),
    "implementation": "src.scoring.heuristic.HeuristicRiskModel",
    "code_version": "b096312b22570259027a8ee147d312bffec8d7ca",
    "training_dataset_version": "0.0.1",
    "artifact_format": "json",
    "params": {
        "revenue_per_employee_floor": "40000",
        "requested_to_revenue_ceiling": "0.20",
    },
}
