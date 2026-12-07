"""Home energy: plan a household's battery around its own electricity tariff.

After a system is connected, the assistant asks for the latest bill, proves
the tariff by recomputing it, and plans the next 24 to 72 hours from the
home's measured use, the weather forecast and that tariff. A plan is a
proposal: it reaches the battery only through set_energy_mode, after the
owner says yes, inside the limits the Aivy platform enforces.

Household tariffs only. The price arithmetic is the calculator in
``aivy_mcp.tariffkit``, copied unchanged from the tariff project.
"""
