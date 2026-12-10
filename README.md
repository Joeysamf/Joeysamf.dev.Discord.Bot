## Discord Command Bot

`bot.py` relays Discord messages beginning with `;` to the configured ER:LC Private Server API. For example, `;h Welcome to the server!` runs `:h Welcome to the server!` in-game.

1. Install dependencies with `poetry install`, or `python -m pip install -e .` if you do not use Poetry.
2. Copy `.env.example` to `.env` and enter only your Discord bot token.
3. In the Discord Developer Portal, enable the **Message Content Intent** for the bot.
4. Start it with `poetry run python bot.py`, or `python bot.py` when installed with `pip`.
5. A member with the Discord **Manage Server** permission runs `;setup` in their server. The bot privately asks for the allowed moderator role IDs, ER:LC API key, ER:LC Bot Authorization key, and status-embed channel ID one at a time. The selected text channel must grant the bot **View Channel**, **Send Messages**, and **Embed Links**. Type `;cancel` in the DM to cancel setup.

Each server has its own ER:LC credentials, allowed roles, and status channel in the local `guilds.json` file. The bot refreshes each server's status embed every 30 seconds. The file is excluded from Git because it contains credentials. The ER:LC API server pack and an active private server are required.

## 📚 API Reference

For full details on all the available endpoints, take a look at the [official ERLC API documentation](https://apidocs.policeroleplay.community/).

## 🤝 Contributing

Have an idea? Found a bug? Contributions are highly appreciated! Please submit issues or pull requests to help make this project better.

## 📜 License

This project is open-source under the MIT License. See the [LICENSE](https://github.com/Joeysamf/erlc-api/blob/master/LICENSE.md) file for more details.

## 🙏 Acknowledgments

Big thanks to the developers of **Emergency Response: Liberty County** for providing this API and creating an incredible role-playing experience.
