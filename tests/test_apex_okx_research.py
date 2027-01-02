import unittest
from unittest.mock import patch
from apex_okx_research import (FIVE,HOUR,QUARTER,add_funding,attach_marks,validate_funding,
                               context_at,download_funding,download_mark_opens)


class OKXResearchTests(unittest.TestCase):
    def test_context_does_not_use_future_hour(self):
        idx=({HOUR+QUARTER:"LONG"},[HOUR,2*HOUR],["SHORT","LONG"])
        self.assertEqual(context_at(idx,HOUR+QUARTER,"LONG"),"CONFLICT")
        self.assertEqual(context_at(idx,2*HOUR,"LONG"),"UNAVAILABLE")

    def test_settled_funding_long_pays_and_short_receives(self):
        bars=[{"timestamp":i*FIVE,"open":100} for i in range(25)]
        rows=[{"timestamp":0,"rate":.001,"mark_open":100},
              {"timestamp":HOUR,"rate":.001,"mark_open":110},
              {"timestamp":2*HOUR,"rate":.001,"mark_open":120}]
        trade={"entry_index":0,"exit_index":12,"entry":100,"stop":95,"direction":"LONG",
               "net_return_pct":0,"net_r":0,"exit_reason":"TARGET"}
        result=add_funding(bars,[trade],rows)[0]
        self.assertAlmostEqual(result["net_return_pct"],-.11)
        self.assertEqual(result["funding_events"],1)
        trade.update(direction="SHORT",stop=105)
        self.assertAlmostEqual(add_funding(bars,[trade],rows)[0]["net_return_pct"],.11)

    def test_missing_funding_gap_and_mark_fail_closed(self):
        with self.assertRaises(ValueError):validate_funding([{"timestamp":0,"rate":0},{"timestamp":9*HOUR,"rate":0}])
        rates=[{"timestamp":i*HOUR,"rate":0} for i in range(3)]
        with self.assertRaises(ValueError):attach_marks(rates,{0:100,2*HOUR:100})

    def test_funding_download_actual_not_predicted(self):
        payload={"code":"0","data":[{"instId":"BTC-USDT-SWAP","fundingTime":str(HOUR),
                                    "realizedRate":"0.001","fundingRate":"0.09"}]}
        with patch("apex_okx_research._get_json",return_value=payload):
            self.assertEqual(download_funding("BTC-USDT-SWAP",0,2*HOUR)[0]["rate"],.001)
        payload["data"][0]["realizedRate"]=""
        with patch("apex_okx_research._get_json",return_value=payload):
            with self.assertRaises(ValueError):download_funding("BTC-USDT-SWAP",0,2*HOUR)

    def test_mark_downloader_uses_closed_open(self):
        payload={"code":"0","data":[[str(HOUR),"110","120","90","115","1"],
                                   [str(2*HOUR),"999","999","999","999","0"]]}
        with patch("apex_okx_research._get_json",return_value=payload):
            self.assertEqual(download_mark_opens("BTC-USDT-SWAP",0,3*HOUR),{HOUR:110})


if __name__=="__main__":unittest.main()
