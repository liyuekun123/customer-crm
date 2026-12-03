"""Private PG native operational score repository, no promotion or provider."""
from postgres_runtime_pool import RuntimePool,endpoint
from prospect_score_repository import ProspectScoreRepository
import prospect_score_service as S


class PrivateProspectScore:
    def __init__(self,pool):
        if not isinstance(pool,RuntimePool) or pool.role!="p3_prospect_score":
            raise ValueError("Private prospect score role required")
        endpoint(pool.root,pool.role,"rehearsal-marker")
        self.pool=pool

    def calculate(self,candidate_id):
        with self.pool.transaction(read_only=True) as c:
            return S.calculate_from_repository(ProspectScoreRepository(c,dialect="postgresql"),candidate_id)

    def get(self,candidate_id):
        with self.pool.transaction(read_only=True) as c:
            return S.get_score_from_repository(ProspectScoreRepository(c,dialect="postgresql"),candidate_id,False)

    def recalculate(self,candidate_id):
        with self.pool.transaction() as c:
            # Consistent evidence snapshot, concurrent score changes conflict.
            # Never retry an uncertain commit or serialization error implicitly.
            c.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            return S.recalculate_from_repository(ProspectScoreRepository(c,dialect="postgresql"),candidate_id)
