"""Target-company title and location filters (titles are real, from the 2026-12-17 board check)."""

import pytest

from src.targets.filters import is_product_role, is_wanted_location


@pytest.mark.parametrize("title", [
    "Head of Product - Business Banking",
    "Head of Product - Personal Banking",
    "Product Lead, Authorization Boost",
    "Senior Product Manager",
    "Product Manager, Credit & Risk",
    "Senior Product Manager, Clients & Accounts",
    "Senior Manager, Product Operations",
    "Product Operations Lead",
    "Group Product Manager",
    "Technical Product Manager",
    "Director of Product Management",
    "Director, Product",
    "VP, Product",
    "Chief Product Officer",
    "Product Owner, Payments",
    "Lead Product Manager - Data Engineering",
    "Senior PM, Growth",
    "Product Director, Receive",
    "Senior Director, Product Management",
    "Director of Product",
    "Senior Product Manager - Product Analytics",
    "Staff Product Manager, Product Data",
    "Group Product Manager, Product Support Tools",
    "Product Manager, Developer Experience (Product Engineering)",
    "Head of Product Operations",
    "Sr. Product Operations Manager",
])
def test_product_roles_are_kept(title):
    keep, reason = is_product_role(title)
    assert keep, (title, reason)


@pytest.mark.parametrize("title,reason", [
    ("Senior Product Designer - Invoicing", "product designer"),
    ("Staff Product Analyst, Marketplace", "product analyst"),
    ("Senior Product Marketing Manager, Growth", "product marketing"),
    ("Director, Product Marketing", "product marketing"),
    ("Head of Product Design", "product design"),
    ("Product Operations Associate", "product operations below senior"),
    ("Product Operations Manager", "product operations below senior"),
    ("Full Stack Software Engineer (EMEA)", "not a product role"),
    ("Product Compliance Senior Manager - Global Safeguarding", "product compliance"),
    ("Engineering Manager, Product", "not a product role"),
    ("Technical Program Manager", "not a product role"),
    ("Head of Global Partnerships and Startup and Ecosystem Products", "not a product role"),
    ("VP of Engineering, Product", "not a product role"),
    ("Director of Engineering - Product Platform", "not a product role"),
    ("Sales Director - Product Lines", "not a product role"),
    ("Product Manager Intern", "internship"),
    ("", "no title"),
])
def test_other_roles_are_dropped_with_a_reason(title, reason):
    assert is_product_role(title) == (False, reason)


@pytest.mark.parametrize("location", [
    "Toronto, Canada",
    "Toronto, ON",
    "Toronto",
    "Toronto, ON; Kitchener-Waterloo, ON",
    "Ottawa, Canada (Remote)",
    "Remote (Canada)",
    "US - Remote",
    "Remote, United States",
    "Remote within Canada or United States",
    "San Francisco, CA, New York, NY, Portland, OR, or Remote within Canada or United States",
    "New York, Seattle, San Francisco, US - Remote",
    "Remote",
    "Montréal, Québec, Canada",
    "Remote: Worldwide",
    "Remote — Global",
    "Remote - Canada",
    "Hybrid - Toronto",
])
def test_wanted_locations(location):
    keep, reason = is_wanted_location(location)
    assert keep, (location, reason)


@pytest.mark.parametrize("location", [
    "Singapore",
    "London - Hybrid",
    "New York, NY",
    "Dublin, Ireland",
    "Remote (EMEA)",
    "Remote - UK",
    "London, United Kingdom",
    "",
])
def test_unwanted_locations(location):
    keep, reason = is_wanted_location(location)
    assert not keep, (location, reason)
