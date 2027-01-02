import unittest
from unittest.mock import patch

from apex_watch_model import fit,predict,choose_threshold,assess,make_features
from apex_watch_metrics import BAR


class WatchModelTests(unittest.TestCase):
    def test_fit_on_train_and_predict_monotonic_separable_case(self):
        train=[{"x":[-2.0,1],"y":0},{"x":[-1,1],"y":0},
               {"x":[1.0,1],"y":1},{"x":[2.0,1],"y":1}]
        model=fit(train,iterations=100)
        self.assertLess(predict(model,[-1,1]),.5)
        self.assertGreater(predict(model,[1,1]),.5)
        self.assertEqual(model["centers"],[0.0,1])
        self.assertGreater(model["scales"][1],0)

    def test_threshold_only_uses_validation_and_fails_closed(self):
        model={"weights":[1],"centers":[0],"scales":[1],"intercept":0,"train_positive_rate":.5}
        bad=[{"x":[2],"y":0} for _ in range(55)]
        self.assertIsNone(choose_threshold(bad,model)[0])
        good=[{"x":[2],"y":1} for _ in range(55)]
        self.assertIsNotNone(choose_threshold(good,model)[0])

    def test_no_threshold_omits_selection_metrics(self):
        model={"weights":[0],"centers":[0],"scales":[1],"intercept":0,"train_positive_rate":.5}
        out=assess([{"x":[1],"y":1}],model,None)
        self.assertIsNone(out["selected"])
        self.assertEqual(out["brier"],.25)

    def test_feature_uses_only_information_as_of_watch(self):
        asset=[{"timestamp":i*BAR,"open":100+i*.1,"high":101+i*.1,
                "low":99+i*.1,"close":100+i*.1,"volume":100+i} for i in range(100)]
        i=80
        watch={"timestamp":i*BAR,"close":asset[i]["close"],"resistance":asset[i]["high"]}
        btc={i*BAR:100+i*.03 for i in range(100)}
        regime=([0,80*BAR],[True,True])
        before=make_features(asset,i,watch,btc,regime,regime)
        asset[81].update(close=999,high=1000,volume=99999)
        btc[81*BAR]=99999
        self.assertIsNotNone(before)
        self.assertEqual(before,make_features(asset,i,watch,btc,regime,regime))


if __name__=="__main__":
    unittest.main()
