class OrderService:
    def __init__(self, repo):
        self.repo = repo

    def fetch(self, order_id):
        record = self.repo.find_by_id(order_id)
        if record is None:
            raise KeyError(order_id)
        return {"order_id": record["id"], "status": record["status"]}
