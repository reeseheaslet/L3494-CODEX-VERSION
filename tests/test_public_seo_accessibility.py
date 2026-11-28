from html.parser import HTMLParser
import xml.etree.ElementTree as ET
import app as union_app


class Tags(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags = []
    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))


def test_public_metadata_and_sitemap_use_canonical_host(monkeypatch):
    monkeypatch.setattr(union_app, 'BASE_URL', 'https://www.local3494.org')
    client = union_app.app.test_client()
    for endpoint, (title, description, path) in union_app.PUBLIC_SEARCH_PAGES.items():
        response = client.get(path)
        assert response.status_code == 200, endpoint
        tags = Tags()
        tags.feed(response.get_data(as_text=True))
        assert ('link', {'rel': 'canonical', 'href': 'https://www.local3494.org' + path}) in tags.tags
        assert any(tag == 'meta' and attrs.get('name') == 'description' and attrs.get('content') == description for tag, attrs in tags.tags)
        assert title in response.get_data(as_text=True)
    root = ET.fromstring(client.get('/sitemap.xml').data)
    urls = {node.text for node in root.iter('{http://www.sitemaps.org/schemas/sitemap/0.9}loc')}
    assert urls == {'https://www.local3494.org' + page[2] for page in union_app.PUBLIC_SEARCH_PAGES.values()}
    assert not any('/members' in url or '/family' in url or '/admin' in url for url in urls)
    assert 'Sitemap: https://www.local3494.org/sitemap.xml' in client.get('/robots.txt').get_data(as_text=True)


def test_contact_labels_and_mobile_menu_relationship():
    html = union_app.app.test_client().get('/contact').get_data(as_text=True)
    tags = Tags()
    tags.feed(html)
    for name in ('name', 'email', 'phone', 'subject', 'message'):
        assert any(tag == 'label' and attrs.get('for') == 'contact-' + name for tag, attrs in tags.tags)
        assert any(tag in ('input', 'textarea') and attrs.get('id') == 'contact-' + name and attrs.get('name') == name for tag, attrs in tags.tags)
    menu = next(attrs for tag, attrs in tags.tags if attrs.get('id') == 'mobile-menu-btn')
    assert menu['aria-label'] == 'Menu'
    assert menu['aria-controls'] == 'mobile-menu'
    assert menu['aria-expanded'] == 'false'
