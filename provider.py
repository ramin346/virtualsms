from decimal import Decimal
import aiohttp


class ProviderError(Exception):
    pass


class Rejected(ProviderError):
    pass


class SMSPool:
    def __init__(self, http, key):
        self.http = http
        self.key = key

    async def request(self, path, *, get=False, idem=None, **data):
        headers = {"Authorization": f"Bearer {self.key}"} if self.key else {}
        if idem:
            headers["Idempotency-Key"] = idem
        options = {"params": data} if get else {"data": data}
        try:
            async with self.http.request(
                "GET" if get else "POST", "https://api.smspool.net" + path,
                headers=headers, allow_redirects=False, **options,
            ) as response:
                result = await response.json(content_type=None)
                if response.status >= 400:
                    if response.status in (400, 401, 403, 422) and isinstance(result, dict):
                        if result.get("success") == 0:
                            raise Rejected()
                    raise ProviderError()
                return result
        except (aiohttp.ClientError, TimeoutError, ValueError) as error:
            raise ProviderError() from error

    async def quote(self, service, country):
        prices = await self.request("/request/pricing", service=service, country=country)
        stock = await self.request("/sms/stock", service=service, country=country)
        if not isinstance(prices, list) or not isinstance(stock, dict):
            raise ProviderError()
        if not prices or int(stock.get("amount", 0)) <= 0:
            raise Rejected()
        return min(Decimal(str(item["price"])) for item in prices), int(stock["amount"])

    async def buy(self, order):
        result = await self.request(
            "/purchase/sms", idem=order["id"], service=order["service"],
            country=order["country"], max_price=order["provider_price"], quantity=1, response="v2",
        )
        if not isinstance(result, dict):
            raise ProviderError()
        purchases = result.get("orders")
        if purchases:
            item = purchases[0]
            return str(item["order_id"]), str(item["number"])
        if result.get("success") == 0 and purchases == []:
            raise Rejected()
        raise ProviderError()
