"""Case-insensitive header mapping the handler tests use in place of http.client's."""


class Headers(dict):
    def get(self, k, d=None):
        for key, v in self.items():
            if key.lower() == k.lower():
                return v
        return d
