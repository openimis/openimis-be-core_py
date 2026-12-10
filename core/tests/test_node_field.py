from types import SimpleNamespace

import graphene
from django.contrib.auth.models import AnonymousUser
from django.test import SimpleTestCase

from core.gql_errors import AuthenticationRequired
from core.schema import node_field


class ExampleNode(graphene.ObjectType):
    class Meta:
        interfaces = (graphene.relay.Node,)

    @classmethod
    def get_node(cls, info, id):
        return cls(id=id)


class Query(graphene.ObjectType):
    node = node_field()


class NodeFieldTest(SimpleTestCase):
    schema = graphene.Schema(query=Query, types=[ExampleNode])
    node_id = graphene.relay.Node.to_global_id("ExampleNode", "1")

    def execute_node_query(self, context):
        return self.schema.execute(
            "query ($id: ID!) { node(id: $id) { id } }",
            variables={"id": self.node_id},
            context=context,
        )

    def test_node_requires_an_authenticated_user(self):
        for context in (None, SimpleNamespace(user=AnonymousUser())):
            with self.subTest(context=context):
                result = self.execute_node_query(context)
                self.assertIsInstance(result.errors[0].original_error, AuthenticationRequired)
                self.assertIsNone(result.data["node"])

    def test_authenticated_user_can_resolve_a_node(self):
        result = self.execute_node_query(SimpleNamespace(user=SimpleNamespace(is_authenticated=True)))
        self.assertIsNone(result.errors)
        self.assertEqual(result.data["node"]["id"], self.node_id)
