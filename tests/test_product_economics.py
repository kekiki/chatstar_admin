import unittest
from types import SimpleNamespace

from product_economics import evaluate_product


class ProductEconomicsTest(unittest.TestCase):
    def test_uses_largest_channel_bonus_and_reports_all_split_scenarios(self):
        product = SimpleNamespace(
            sku='starter', currency_code='USD', currency_price=1.00,
            diamonds=900, reward_diamonds=50, channel_rewards={'paypal': 100},
            vip_days=0, call_card_num=0, match_card_num=0, chat_card_num=0,
        )
        result = evaluate_product(product, diamonds_per_usd=1000, net_revenue_bps=8500)
        self.assertEqual(result['total_diamonds'], 1000)
        self.assertAlmostEqual(result['scenarios']['personal_regular']['host_and_guild_cost'], 0.51)
        self.assertAlmostEqual(result['scenarios']['guild_recruiting']['host_and_guild_cost'], 0.68)
        self.assertTrue(result['scenarios']['guild_recruiting']['safe'])

    def test_cards_and_vip_are_not_marked_safe_without_cost_inputs(self):
        product = SimpleNamespace(
            sku='vip', currency_code='USD', currency_price=9.99,
            diamonds=0, reward_diamonds=0, channel_rewards={},
            vip_days=30, call_card_num=1, match_card_num=0, chat_card_num=0,
        )
        result = evaluate_product(product, diamonds_per_usd=1000)
        self.assertEqual(len(result['warnings']), 2)
        self.assertIn('会计入主播收益', result['warnings'][0])
        self.assertFalse(result['scenarios']['personal_regular']['safe'])


if __name__ == '__main__':
    unittest.main()
