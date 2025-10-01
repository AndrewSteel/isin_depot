# ISIN Depot

A Home Assistant custom integration for tracking investment portfolios and securities (stocks, ETFs, funds) using ISIN identifiers.

## Features

- **Portfolio Management**: Create multiple portfolios (depots) with different base currencies
- **Real-time Price Tracking**: Automatically fetch current prices from ING's public API for securities traded on various exchanges
- **Investment Tracking**: Track individual purchases with quantity, buy price, fees, and purchase date
- **Smart Polling**: Dynamic update intervals based on market hours (faster during trading hours, slower when markets are closed)
- **Multi-Exchange Support**: Support for German exchanges (XETRA, Frankfurt, Stuttgart, Direkthandel) and US markets (NYSE, NASDAQ)
- **Portfolio Valuation**: Automatic calculation of current portfolio values based on real-time prices

## Supported Exchanges

The integration includes market hours for the following exchanges:

### German Exchanges

- **XETRA** (ETR) - 09:00-17:30 CET
- **Frankfurt** (FRA) - 08:00-22:00 CET
- **Stuttgart** (STU) - 08:00-22:00 CET
- **Direkthandel** (TGT) - 08:00-22:00 CET
- **München** (MUC) - 08:00-22:00 CET
- **Hamburg** (HAM) - 08:00-22:00 CET
- **Hannover** (HAJ) - 08:00-22:00 CET
- **Düsseldorf** (DUS) - 08:00-20:00 CET
- **Berlin** (BEB) - 08:00-20:00 CET

### US Exchanges

- **Nasdaq** (UTC) - 09:30-16:00 EST
- **New York Stock Exchange** (USC) - 09:30-16:00 EST

**Note**: For exchanges not listed above, the integration will use your configured polling interval continuously without market-hour-based adjustments.
**Note**: The *exchange codes*, e.g. **USC** for the New York Stock Exchange, originate from the ING API and do not necessarily correspond to the standard codes, which in this case would be **NYSE**.

## Entities Created

### Per Portfolio (Depot)

**Depot Value Total** sensor: Shows the total current value of all investments in the portfolio

### Per Instrument (Security)

**ISIN Price Value** sensor: Current price of the security with additional attributes:

- Exchange code
- Currency
- Security name
- Price change (absolute and percentage)
- Last update timestamp

### Per Investment (Position)

**Investment Value** sensor: Current value of the position (quantity × current price) with attributes:

- ISIN
- Quantity
- Buy price
- Fees
- Purchase date
- Cost basis

## Installation (manual)

Since the integration is not yet available via HACS, it must be installed manually:

1. Copy the `isin_depot` directory into your Home Assistant `custom_components` folder:

   ```bash
   config/custom_components/isin_depot/
   ```

2. Restart Home Assistant.

3. Go to **Settings → Devices & Services → Integrations → Add Integration** and search for **ISIN Depot**.

## Usage

### Creating a Portfolio

1. Add the integration and select **Create Portfolio**
2. Enter a unique portfolio name and select the base currency (EUR, USD, GBP, CHF, JPY)

### Adding a Security (Instrument)

1. Add the integration again and select **Add Instrument**
2. Enter the 12-character ISIN (e.g., `US0378331005` for Apple)
3. Select the exchange and currency you want to track
4. Set the polling interval (default: 60 seconds)

### Adding an Investment (Position)

1. Add the integration and select **Add Investment**
2. Select the portfolio and the security
3. Enter:
   - Quantity (number of shares/units)
   - Buy price per unit
   - Fees (optional)
   - Purchase date

The integration supports decimal input in various formats:

- English: `1,234.56` or `1234.56`
- German: `1.234,56` or `1234,56`

## Device Organization

The integration creates logical devices for better organization:

- **Portfolio Devices**: Each portfolio appears as a separate device containing all its investments
- **Instruments Hub**: All securities are grouped under a single "Instruments Hub" device

Navigate to **Settings → Devices & Services → Entities** to see the hierarchical structure.

## Configuration

### Update Intervals

- **Market Open**: 60 seconds (when exchange is open)
- **Market Closed**: 15 minutes (uses cached data to reduce API calls)
- **Unknown Markets**: Uses your configured interval

You can adjust the polling interval for **Market Open** via **Integration Options** for each instrument.

## Data Source

Price data is fetched from ING's public component API:

```
https://component-api.wertpapiere.ing.de/api/v1/
```

No authentication is required. The API provides real-time or delayed quotes depending on the exchange.

## Limitations

- **Currency Conversion**: Currently not implemented. All values are displayed in the portfolio's base currency without conversion
- **Historical Data**: Only current prices are tracked, no historical price charts
- **Dividends**: Not tracked
- **Transactions**: Only purchases are supported (no sales, transfers, or splits)

## Future Enhancements

Planned features:

- Currency conversion using exchange rates
- Sale transactions and realized gains/losses
- Performance metrics (ROI, absolute/percentage gains)
- Historical value tracking
- Dividend tracking
- Transaction history

## Troubleshooting

### No price data available

- Check if the ISIN is correct (12 alphanumeric characters)
- Verify the exchange code is valid for this security
- Try selecting a different exchange or use the default exchange (no exchange code)

### Values not updating

- Check the integration's log for API errors
- Verify your Home Assistant has internet access
- The market might be closed (check market hours)

### Incorrect portfolio totals

- Ensure all investments reference valid instruments
- Check for currency mismatches (shown in entity attributes)

## Support

For issues, feature requests, or questions, please open an issue on GitHub.

## License

This project is provided as-is for personal use. The integration uses publicly available data from ING's API.

---

**Disclaimer**: This integration is not affiliated with or endorsed by ING. Price data is provided for informational purposes only. Always verify values with your broker before making investment decisions.
